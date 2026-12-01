# Propuesta: persistencia y refresco programado del data_store

> **Para:** equipo de infraestructura (AKS).
> **Estado:** propuesta; no implementada. No cambia nada del despliegue actual.

## Problema

En AKS el `data_store` (JSON por cuadro en `orchestrator/memory/data_store/`) vive dentro de la imagen del backend.
El panel `/sync` puede refrescarlo sin reconstruir la imagen, pero lo escrito se pierde cuando el pod se reinicia.
Lo mismo pasa con lo que el panel guarda en `data_store/_admin/`: el historial del sync, el `manifest.json` y las
credenciales de la API BDE cambiadas desde el panel. Por eso, hoy los datos frescos en PROD dependen de un rebuild con
el stage `ingest` del `backend/Dockerfile`, que tarda unos 20 minutos.

## Propuesta

1. **PVC para el data_store.** Un PersistentVolumeClaim (`ReadWriteOnce`, ~1 Gi) montado en
   `/app/orchestrator/memory/data_store`.
   - Un `initContainer` con la misma imagen copia los JSON de la imagen al volumen **sólo si el volumen está vacío**
     (primer arranque):
     `sh -c '[ -z "$(ls -A /data)" ] && cp -a /app/orchestrator/memory/data_store/. /data/ || true'`.
   - Con esto, el sync on-demand, el historial, el manifest y las credenciales BDE sobreviven a los reinicios.
2. **CronJob de refresco** (2 veces al día, por ejemplo 07:30 y 13:30 hora de Chile):
   - Llama a `POST /api/admin/sync` (`{"mode": "full"}`) con auth Basic. El usuario y la clave salen de un Secret
     con `ADMIN_SYNC_USER`/`ADMIN_SYNC_PASS`.
   - Aplica un *freshness check*: si el último job exitoso (`GET /api/admin/sync/history?limit=1`) tiene menos de
     20 h, no hace nada.
   - Al terminar consulta `GET /api/admin/manifest`. Si `validation_errors > 0` en el reporte del job, deja el pod
     del CronJob en error para que alerte.
   - Antes de escribir, el backend ya hace un *preflight* de las credenciales BDE y responde 409 si la API las
     rechaza.
3. **Retirar el stage `ingest` del `backend/Dockerfile`** cuando lo anterior esté en producción. La imagen pasa a
   ser sólo código, y el build baja de unos 20 minutos a 1 o 2.

## Riesgos y condiciones

- **Una réplica.** Los jobs del sync viven en la memoria del proceso (1 réplica, 1 worker uvicorn). Con
  `ReadWriteOnce` y varias réplicas habría dos escritores. Mantener `replicas: 1` o mover los jobs a una cola.
- **Permisos.** El usuario del contenedor necesita escribir en el volumen (`fsGroup` en el `securityContext`).
- **Respaldo.** Hay que respaldar el PVC (snapshot diario) o aceptar que el initContainer re-siembre desde la imagen.
- **Credenciales BDE.** Con el PVC, una clave cambiada desde el panel queda persistente. Los secrets de GitHub siguen
  siendo el valor por defecto si se borra el archivo (botón "Restablecer").
