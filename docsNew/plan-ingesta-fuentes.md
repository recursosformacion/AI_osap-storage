# Plan de incorporación de fuentes externas a OSAP

Estado: planificado, 2026-12-02. Implementación en `osap-storage`; no mezclar con
Chorus ni con los servicios de Auth/Support.

## 1. Objetivo

Incorporar de forma controlada obras, partituras, facsímiles y autoridades de las
fuentes externas, **sin duplicar entidades**, respetando derechos y manteniendo el
maestro de storage como fuente de verdad.

La ficha pública seguirá leyendo storage. El índice solo contendrá campos de
búsqueda/filtrado. No se copiarán imágenes restringidas ni ficheros de OSAP.

## 2. Principios

1. **Derechos primero:** solo dominio público, CC0, CC BY, CC BY-SA, Open Government
   o permiso explícito. Si el derecho es desconocido, el candidato queda bloqueado.
2. **No duplicar:** se enlaza por identificador externo; las coincidencias dudosas
   van a revisión, nunca a fusión automática.
3. **No copiar imágenes:** se guarda el manifiesto IIIF y la URL; el visor las pide
   al proveedor. Para OMR se descargan temporalmente y se borran.
4. **Idempotencia y reanudación:** cada conector tiene cursor, lote y log; repetir
   una ejecución no crea duplicados.
5. **Trazabilidad:** cada campo importado guarda proveedor, URL, fecha y confianza.
6. **Revisión:** lo dudoso va a una cola de revisión; no se publica automáticamente.
7. **Coste controlado:** APIs con rate limit, caché, lotes y workers en segundo plano.

## 3. Arquitectura

```
descubrir → descargar metadatos/manifiesto → normalizar → deduplicar
        → candidato/revisión → crear/enlazar persona·obra·recurso
        → OMR (si facsímil) → partes/audio → publicar → indexar búsqueda
```

### Componentes

- **Registro de proveedores** (`config/sources.yaml`): id, tipo, base URL, API,
  licencia por defecto, rate limit, habilitado, prioridad.
- **Cola de trabajos** (tabla `ingest_jobs` + worker systemd): estado, cursor,
  proveedor, contadores, último error.
- **Candidatos** (`ingest_candidates`): payload normalizado, puntuación de match,
  decisión (`pending`, `accepted`, `rejected`, `blocked_rights`).
- **Recursos** (`resources`): ampliar con `source_system`, `source_url`,
  `iiif_manifest`, `shelfmark`, `rights`, `license`, `page_count`, `thumbnail`,
  `metadata_json`, `resource_type='facsimile'|'score'|'audio'`.
- **Identificadores externos**: reutilizar `persons_identity` y crear
  `works_external_ids` si no existe un equivalente.
- **Evidencia**: reutilizar `persons_evidence` y el patrón de auditoría de storage.

### Derechos

Estados permitidos: `public_domain`, `cc0`, `cc_by`, `cc_by_sa`, `open_gov`.
`rights_unknown` y `restricted` no se publican; se guardan solo como candidatos
bloqueados. Se conserva la URL de la licencia y el texto de atribución.

## 4. Fuentes y prioridad

### Fase 1 — Autoridades y metadatos (bajo riesgo, alto impacto)

| Fuente | Uso | API | Licencia |
|---|---|---|---|
| data.bnf.fr | Personas, obras, fechas, relaciones, IDs BnF | RDF/JSON-LD/SPARQL | BnF abierta |
| DNB/GND | Personas, fechas, ocupaciones, GND ID | RDF/SPARQL | GND CC0 |
| id.loc.gov | LCSH, nombres y materias | JSON/RDF | Dominio público EE. UU. |
| Wikidata/VIAF | IDs y enlaces | API/SPARQL | CC0/CC BY |

Objetivo: completar fichas y `sameAs`; no crea obras nuevas por sí solo.

### Fase 2 — Partituras y facsímiles prioritarios

| Fuente | Uso | Acceso |
|---|---|---|
| CPDL/ChoralWiki | Repertorio coral y SATB | MediaWiki API |
| IMSLP | Obras y partituras | Ya integrado; seguir por categorías |
| LOC Notated Music | Partituras históricas | JSON API + IIIF |
| BNE Digital | Fondo español | Catálogo/IIIF/OAI |
| Gallica | Facsímiles franceses | IIIF/SRU |
| Mutopia | LilyPond/PDF/MIDI | Repositorio |
| OpenScore | MusicXML/MEI | GitHub |
| PDMX | Corpus masivo | Ya integrado |

### Fase 3 — IIIF y agregadores

| Fuente | Uso | Acceso |
|---|---|---|
| British Library | Facsímiles y metadatos | IIIF/datos libres |
| BSB/MDZ | Facsímiles alemanes | IIIF/OAI |
| Bodleian | Manuscritos | IIIF |
| e-codices | Manuscritos medievales | IIIF |
| Europeana Music | Agregador | API con clave; derechos por ítem |

### Fase 4 — Casos especiales

- **Cantorion**: alto valor SATB, pero sin API pública clara. No hacer scraping
  masivo. Revisar términos y licencia por obra; solo importación selectiva o enlaces.
- **Highland Music Trust/HMS/Tobar an Dualchais**: repertorio escocés; ya usados
  HMS/Highland. Revisar derechos de audio.
- **Choralia**: audio de estudio; licencia a revisar antes de enlazar.

## 5. Pipeline por tipo

### A. Autoridad (persona)

1. Buscar por nombre y variantes Mac/Mc.
2. Consultar BNF/GND/LCSH/Wikidata/VIAF.
3. Puntuar coincidencia: ID externo, fechas, ocupación, obras.
4. Si hay ID externo exacto → enlazar.
5. Si solo coincide el nombre → candidato a revisión.
6. Aplicar solo campos vacíos; no sobrescribir datos revisados.

### B. Obra/partitura

1. Descubrir por API/búsqueda/categoría.
2. Normalizar título, compositor, catálogo, año, género, instrumentación, fuentes.
3. Emparejar con obra existente por ID externo o por título+compositor+catálogo.
4. Crear candidato con licencia y URL.
5. Si es PDF/imagen → recurso `facsimile`/`score`; si es MusicXML/MIDI →
   recurso `score`.
6. Adjuntar al espacio/trabajo solo tras revisión.

### C. Facsímil → partes

1. Verificar licencia.
2. Descargar páginas IIIF temporalmente.
3. Audiveris → MusicXML.
4. Revisión humana de la transcripción.
5. Generar partes PDF y audio de ensayo.
6. Adjuntar como `part`/`audio` con `part_label`.
7. Borrar las imágenes temporales.

## 6. Tareas de implementación

### Sprint 0 — Base

- [ ] Migración `ingest_jobs`, `ingest_candidates`, `source_collections`.
- [ ] Ampliar `resources` con campos IIIF/derechos/shelfmark/metadata.
- [ ] Tabla `works_external_ids` (o reutilizar identidades existentes).
- [ ] `config/sources.yaml` con proveedores y límites.
- [ ] Worker systemd con cursor, logs y reintentos.
- [ ] Comando `--dry-run` y `--limit` para todos los conectores.
- [ ] Tests de normalización, derechos y deduplicación.

### Sprint 1 — Autoridades

- [ ] Conector BNF.
- [ ] Conector GND.
- [ ] Conector LCSH/id.loc.gov.
- [ ] Informe de coincidencias y cola de revisión.
- [ ] Aplicar solo IDs y campos vacíos con confianza ≥0,95.
- [ ] Medir duplicados evitados.

### Sprint 2 — CPDL/LOC/BNE

- [ ] CPDL: categorías, licencias, PDF/MIDI, `part_label`.
- [ ] LOC: búsqueda JSON + manifiestos IIIF; filtro de derechos.
- [ ] BNE: catálogo/IIIF/OAI; filtro de derechos.
- [ ] Deduplicación contra IMSLP/PDMX.
- [ ] Visor de facsímil (OpenSeadragon/Mirador) en Chorus.

### Sprint 3 — OMR

- [ ] Piloto Audiveris con 20 páginas.
- [ ] Medir precisión, tiempo y coste.
- [ ] Cola de revisión de transcripciones.
- [ ] Generación de partes/audio desde MusicXML.

### Sprint 4 — IIIF y agregadores

- [ ] Conector IIIF genérico (Gallica, BL, BSB, Bodleian, e-codices).
- [ ] Europeana con API key y filtro de derechos.
- [ ] Normalización de metadatos heterogéneos.
- [ ] Informe de fuentes y tasas de error.

### Sprint 5 — Cantorion y cierre

- [ ] Revisión legal/términos de Cantorion.
- [ ] Importación selectiva o solo enlaces.
- [ ] Panel de administración de fuentes y candidatos.
- [ ] Métricas y monitorización.
- [ ] Documentación de operación y rollback.

## 7. Matching y calidad

- IDs externos primero; nunca fusionar personas solo por nombre.
- Fechas incompatibles → no fusionar.
- Título+compositor+catálogo para obras; si hay duda, revisión.
- Guardar siempre `provider`, `source_url`, `license`, `retrieved_at`.
- Aplicar campos vacíos; no pisar datos ya revisados.
- Etiquetar procedencia y confianza en la evidencia.

## 8. Métricas

- Obras nuevas y recursos por fuente.
- Porcentaje de candidatos aceptados/rechazados/bloqueados por derechos.
- Duplicados detectados y evitados.
- Cobertura de campos: año, instrumentación, género, época, descripción.
- OMR: páginas procesadas, precisión, tiempo, revisión manual.
- Coste de almacenamiento y ancho de banda.
- Latencia y errores por proveedor.

## 9. Riesgos

| Riesgo | Mitigación |
|---|---|
| Derechos inciertos | Filtro por licencia; bloquear y enlazar solo |
| Duplicados | IDs externos + revisión; no auto-merge |
| Metadatos pobres | Normalizar; completar con autoridades; revisión |
| OMR erróneo | Revisión humana y comparación con facsímil |
| Rate limits/bloqueos | Lotes, caché, User-Agent, pausas, APIs oficiales |
| Coste de imágenes | No copiar; IIIF remoto; temporales para OMR |
| Índice lento | No meter fichas en el índice; solo filtros |

## 10. Primer entregable

Un **dry-run** que:

1. Lea `config/sources.yaml`.
2. Consulte una fuente de autoridades (GND) y una de facsímiles (LOC).
3. Genere candidatos normalizados sin escribir en maestros.
4. Produzca un informe CSV/JSON con derechos, match y campos propuestos.
5. Permita revisar 20 candidatos antes de habilitar cualquier escritura.

Con eso se valida el modelo de datos y el flujo antes de escalar a CPDL/BNE/Gallica.
