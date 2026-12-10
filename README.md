# Integración Ocean: Oracle Cloud Infrastructure (OCI) → Port

Integración personalizada de [Port Ocean](https://ocean.port.io/) que exporta el inventario de OCI
al catálogo de Port. Corre en **GKE** y se autentica en OCI con **Workload Identity Federation**:
no se guarda ninguna llave de API de OCI.

## Qué exporta

| Grupo | Kinds (`port-app-config.yml`) | Blueprint(s) |
|---|---|---|
| Base | `region`, `compartment` (jerarquía completa, raíz = tenancy) | `ociRegion`, `ociCompartment` |
| Cómputo | `compute-instance` | `ociComputeInstance` |
| Kubernetes | `oke-cluster`, `oke-node-pool` (con sus nodos → instancias), `oke-virtual-node-pool` | `ociOkeCluster`, `ociOkeNodePool`, `ociOkeVirtualNodePool` |
| Contenedores | `container-instance`, `container-repository` (OCIR) | `ociContainerInstance`, `ociContainerRepository` |
| Serverless | `functions-application`, `function` | `ociFunctionsApplication`, `ociFunction` |
| Red | `vcn`, `subnet`, `load-balancer`, `network-load-balancer` | `ociVcn`, `ociSubnet`, `ociLoadBalancer` |
| Almacenamiento | `bucket` (incluye acceso público, versionado y KMS), `block-volume` | `ociBucket`, `ociBlockVolume` |
| Bases de datos | `autonomous-database`, `db-system`, `mysql-db-system` | `ociAutonomousDatabase`, `ociDbSystem`, `ociMysqlDbSystem` |

Relaciones: todo → `compartment` y `region`; compartment → compartment padre; cluster → VCN;
node pool → cluster y → instancias (nodos); subnet → VCN; LB/NLB → subnets; ADB/DB System → subnet;
function → application → subnets. Cada entidad trae `link` a la consola de OCI y los tags
freeform/defined.

## Arquitectura de autenticación (GKE → OCI, sin llaves)

```
Pod en GKE (KSA ocean-oracle-oci-sa)
  │ token proyectado de la ServiceAccount (aud=oci-workload-identity-federation, 1 h, rotado por kubelet)
  ▼
OCI IAM Identity Domain  POST /oauth2/v1/token  (RFC 8693 token exchange, client = app confidencial)
  │ valida la firma con el JWKS público del cluster GKE (Identity Propagation Trust)
  │ regla: sub eq system:serviceaccount:port-ocean:ocean-oracle-oci-sa → usuario de servicio
  ▼
UPST de 60 min ligado a una llave RSA efímera en memoria → firma de cada llamada a las APIs de OCI
```

`oci.auth.signers.TokenExchangeSigner` (SDK oficial) hace el intercambio y lo renueva solo. El
único secreto es el *client secret* de la app confidencial, que no sirve por sí solo: hace falta
además un JWT válido emitido por tu cluster para esa ServiceAccount.

## Despliegue paso a paso

### 1. Obtener el issuer OIDC del cluster GKE
```bash
kubectl get --raw /.well-known/openid-configuration | jq -r .issuer
# https://container.googleapis.com/v1/projects/<P>/locations/<L>/clusters/<C>
curl -s "<ISSUER>/.well-known/openid-configuration" | jq .jwks_uri   # debe responder públicamente
```

### 2. Configurar OCI (una sola vez, con un perfil de administrador en `~/.oci/config`)
```bash
pip install oci
python deploy/oci/setup_federation.py \
  --domain-url https://idcs-xxxx.identity.oraclecloud.com \
  --domain-name Default \
  --gke-issuer "<ISSUER>" \
  --namespace port-ocean --service-account ocean-oracle-oci-sa \
  --dry-run          # revisa la salida y luego ejecútalo sin --dry-run
```
El script es idempotente. Crea o reutiliza el usuario de servicio, el grupo, la política de solo
lectura, la app confidencial y la Identity Propagation Trust, e imprime `clientId` / `clientSecret`.
**El secret solo se muestra cuando se crea la app.**

Política aplicada (mínimo privilegio: solo metadatos, nunca el contenido de objetos ni de secretos):
`inspect all-resources` + `read` de `instance-family, cluster-family, compute-container-family,
repos, functions-family, virtual-network-family, load-balancers, network-load-balancers, buckets,
volume-family, autonomous-database-family, database-family, mysql-family`. **No** se usa
`read all-resources`, porque incluiría `read objects` y `read secret-bundles`.

### 3. Construir y publicar la imagen (Artifact Registry)
```bash
docker build -t us-docker.pkg.dev/<PROYECTO>/<REPO>/port-ocean-oracle-oci:0.1.0 .
docker push   us-docker.pkg.dev/<PROYECTO>/<REPO>/port-ocean-oracle-oci:0.1.0
```

### 4. Crear el Secret de Kubernetes
Credenciales de Port: *Builder → ⋯ → Credentials*.
```bash
kubectl create namespace port-ocean
kubectl -n port-ocean create secret generic ocean-oracle-oci-secrets \
  --from-literal=OCEAN__PORT__CLIENT_ID='<port client id>' \
  --from-literal=OCEAN__PORT__CLIENT_SECRET='<port client secret>' \
  --from-literal=OCEAN__INTEGRATION__CONFIG__CLIENT_SECRET='<OCI app client secret>'
```
(Si usan Secret Manager / External Secrets, generen ese mismo Secret con esas tres llaves.)

### 5. Instalar con Helm
Completa los `<CHANGE_ME>` de `deploy/helm/values-gke.yaml` y luego:
```bash
helm repo add port-labs https://port-labs.github.io/helm-charts && helm repo update
helm upgrade --install oracle-oci port-labs/port-ocean -n port-ocean -f deploy/helm/values-gke.yaml
kubectl -n port-ocean logs deploy/<release> -f    # busca "OCI integration ready"
```

## Configuración

| Parámetro | Default | Descripción |
|---|---|---|
| `tenancyOcid` / `homeRegion` | — (obligatorios) | Tenancy y región home |
| `authMethod` | `workload_identity_federation` | También `api_key` (desarrollo local) o `instance_principal` |
| `regions` | todas las suscritas | Lista de regiones a escanear |
| `compartmentIds` / `includeSubcompartments` / `excludeCompartmentIds` | tenancy completa / `true` / — | Alcance. Excluir un compartment excluye todo su subárbol |
| `maxConcurrency` | `10` | Llamadas simultáneas a OCI |
| `domainUrl`, `clientId`, `clientSecret`, `tokenFilePath` | — | Federación |

Selectores por kind en Port (*Data sources → OCI → Mapping*): `regions`, `includeInactive`
(incluye TERMINATED/DELETED) y, en `oke-node-pool`, `includeNodes`.

## Comportamiento ante errores (protección del catálogo)
- **401/403/404 en un compartment, región o servicio** (sin permiso, o el servicio no existe en esa
  región): se registra un `WARNING "Skipping …"` y la resync continúa.
- **Cualquier otro error** (5xx tras los reintentos, red, token): la resync falla y **Ocean omite la
  fase de borrado**, así que una caída transitoria de OCI nunca borra entidades en Port.
- **Arranque**: si la federación o la política están mal, el pod falla al iniciar con un mensaje que
  indica qué revisar (CrashLoop visible en lugar de resyncs vacías).
- Reintentos con backoff exponencial (`oci.retry.DEFAULT_RETRY_STRATEGY`). Compartments y
  regiones se cachean 15 min.

## Desarrollo y pruebas
```bash
python -m venv .venv && .venv/Scripts/pip install poetry && poetry install
poetry run pytest          # 65 pruebas: mapeos JQ vs blueprints vs modelos reales del SDK, auth, fan-out, errores
cp .env.example .env       # authMethod=api_key para correr localmente
poetry run python debug.py
```

## Troubleshooting
| Síntoma | Causa probable |
|---|---|
| `Projected ServiceAccount token not found` | Faltan `extraVolumes` / `extraVolumeMounts` en los valores de Helm |
| `OCI token exchange failed … invalid_client` | `clientId`/`clientSecret` incorrectos, o la app no está activa |
| `token exchange failed` con 400/401 por el JWT | El `issuer` de la trust no coincide exactamente, o la regla `sub eq …` no coincide con namespace/KSA |
| `Skipping <kind> … 404 NotAuthorizedOrNotFound` | Falta un statement `read <familia>` en la política, o el servicio no existe en esa región |
| Entidades sin relación a subnet/VCN | El recurso relacionado está fuera del alcance (otro compartment o región) |
