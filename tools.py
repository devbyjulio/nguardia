# tools.py
import os
from typing import List, Optional, Literal, Dict, Any

from dotenv import load_dotenv
import pyodbc

# Azure AI Search
from azure.core.credentials import AzureKeyCredential
from azure.search.documents import SearchClient
from azure.search.documents import SearchClient
from azure.search.documents.models import (
    VectorizableTextQuery,
    QueryType,
    QueryAnswerType,
)
load_dotenv()

# =============================================================================
# 1. Conexión genérica a Azure SQL + ejecución de queries
# =============================================================================

AZURE_SQL_CONNECTION_STRING = os.environ.get("AZURE_SQL_CONNECTION_STRING")

if not AZURE_SQL_CONNECTION_STRING:
    print(
        "[WARN] AZURE_SQL_CONNECTION_STRING no está configurado. "
        "Las funciones SQL no podrán conectarse a la base de datos."
    )


def _get_sql_conn():
    """
    Abre una conexión a Azure SQL usando la cadena en AZURE_SQL_CONNECTION_STRING.
    """
    if not AZURE_SQL_CONNECTION_STRING:
        raise RuntimeError(
            "AZURE_SQL_CONNECTION_STRING no está definido en las variables de entorno."
        )
    return pyodbc.connect(AZURE_SQL_CONNECTION_STRING)


def ejecutar_sql(
    query: str,
    params: Optional[List[Any]] = None,
    fetch: Literal["all", "one", "none"] = "all",
) -> Any:
    """
    Ejecuta un query SQL genérico sobre Azure SQL.

    Parámetros:
        query: sentencia SQL (puede contener parámetros ?).
        params: lista de parámetros para el query.
        fetch:
            - "all"  -> devuelve lista de dicts (todas las filas).
            - "one"  -> devuelve un dict (una fila) o None.
            - "none" -> no hace fetch; devuelve rowcount (útil para INSERT/UPDATE/DELETE).

    Devuelve:
        - Para SELECT con fetch="all": List[Dict[str, Any]]
        - Para SELECT con fetch="one": Dict[str, Any] | None
        - Para no-select con fetch="none": int (rowcount)
    """
    if params is None:
        params = []

    conn = None
    try:
        conn = _get_sql_conn()
        cursor = conn.cursor()
        cursor.execute(query, params)

        if fetch == "none":
            # Operación tipo INSERT/UPDATE/DELETE
            conn.commit()
            return cursor.rowcount

        # Asumimos SELECT
        columns = [col[0] for col in cursor.description]

        if fetch == "one":
            row = cursor.fetchone()
            if not row:
                return None
            return {col: val for col, val in zip(columns, row)}

        # fetch == "all"
        rows = cursor.fetchall()
        return [
            {col: val for col, val in zip(columns, row)}
            for row in rows
        ]

    except Exception as e:
        # Puedes ajustar el manejo de errores según tu necesidad
        return {"error": str(e)}
    finally:
        if conn is not None:
            conn.close()


# =============================================================================
# 2. Consulta a la base vectorial en Azure AI Search
# =============================================================================

AZURE_SEARCH_ENDPOINT = os.environ.get("AZURE_SEARCH_ENDPOINT")
AZURE_SEARCH_API_KEY = os.environ.get("AZURE_SEARCH_API_KEY")

if not AZURE_SEARCH_ENDPOINT or not AZURE_SEARCH_API_KEY:
    print(
        "[WARN] Azure AI Search no está completamente configurado. "
        "Setea AZURE_SEARCH_ENDPOINT y AZURE_SEARCH_API_KEY para habilitar la búsqueda vectorial."
    )

# Puedes reutilizar las variables existentes de tu proyecto
DEFAULT_SEARCH_INDEX_NAME = os.environ.get("KYC_SEARCH_INDEX_NAME")
DEFAULT_VECTOR_FIELD = os.environ.get("KYC_VECTOR_FIELD", "contentVector")
DEFAULT_TEXT_FIELD = os.environ.get("KYC_TEXT_FIELD", "chunk")


def _get_search_client(index_name: str) -> Optional[SearchClient]:
    """Crea un SearchClient para un índice dado, o None si no está configurado."""
    if not AZURE_SEARCH_ENDPOINT or not AZURE_SEARCH_API_KEY:
        return None

    credential = AzureKeyCredential(AZURE_SEARCH_API_KEY)
    client = SearchClient(
        endpoint=AZURE_SEARCH_ENDPOINT,
        index_name=index_name,
        credential=credential,
    )
    return client


SEMANTIC_CONFIG_NAME = "rag-1763192128181-kyc-historico-minera-semantic-configuration"

def kyc_historico(
    query: str,
    score_threshold: float = 0.8,
) -> Optional[str]:
    """
    Busca en el índice KYC histórico usando búsqueda semántica + vectorial
    y devuelve SOLO el texto del chunk más relevante (o None si no pasa el umbral).

    Retorna:
        - str: contenido de `chunk` del documento mejor rankeado
        - None: si no hay answers semánticas o el score < score_threshold
    """
    index_name = DEFAULT_SEARCH_INDEX_NAME
    vector_field = DEFAULT_VECTOR_FIELD

    if not index_name:
        raise RuntimeError(
            "No se especificó index_name y DEFAULT_SEARCH_INDEX_NAME no está definido."
        )

    client = _get_search_client(index_name)
    if client is None:
        raise RuntimeError(
            "Azure AI Search no está configurado (endpoint o api key faltante)."
        )

    # nº de vecinos y resultados
    k = 5

    vector_query = VectorizableTextQuery(
        text=query,
        k_nearest_neighbors=k,
        fields=vector_field,
    )

    # Búsqueda híbrida: texto + vector + semántica
    results = client.search(
        search_text=query,
        vector_queries=[vector_query],
        top=k,
        query_type=QueryType.SEMANTIC,
        semantic_configuration_name=SEMANTIC_CONFIG_NAME,
        query_answer=QueryAnswerType.EXTRACTIVE,
    )

    # Answers semánticas (resumen del motor semántico)
    answers = results.get_answers() if hasattr(results, "get_answers") else []
    if not answers:
        return None

    best = answers[0]

    # Validar score de la semantic answer
    if best.score is None or best.score < score_threshold:
        return None

    best_key = best.key  # normalmente coincide con chunk_id

    # Buscar el documento real asociado al answer
    for r in results:
        doc = dict(r)
        if doc.get("chunk_id") == best_key:
            # devolvemos SOLO el texto del chunk
            return doc.get("chunk")

    # Si por alguna razón no encontramos el doc, devolvemos el texto del answer
    return best.text

def preguntas_por_giro(giro: str) -> Dict[str, Any]:
    """
    Devuelve los requerimientos/documentos solicitados para un determinado giro
    (tipo_cliente) de KYC/PLAFT, en un formato amigable para un LLM.

    Giros soportados:
        - 'CAMBISTA'
        - 'MINERA'
        - 'FINTECH'
        - 'ORIGEN DE FONDOS'
        - 'TRANSFERENCIAS AL EXTERIOR'
    """

    sql = """
        SELECT
            tipo_persona,
            tipo_cliente,
            documentos_solicitados
        FROM dbo.requerimientos
        WHERE UPPER(tipo_cliente) = UPPER(?);
    """

    filas: List[Dict[str, Any]] = ejecutar_sql(sql, params=[giro], fetch="all") or []

    resultado: Dict[str, Any] = {
        "input": {
            "giro": giro,
        },
        "requerimientos": {
            "existe": len(filas) > 0,
            "total_registros": len(filas),
            "registros": filas,
        }
    }

    return resultado


# =============================================================================
# 3. Orquestador de consultas SQL (usa ejecutar_sql)
# =============================================================================
SQL_RIESGOS = """
SELECT
    cliente,
    codigo_unico,
    tipo_cliente,
    fecha_ingreso,
    solicito_ingreso,
    responsable_ingreso,
    motivo,
    comentario
FROM dbo.riesgos
WHERE numero_documento = ?;
"""

SQL_NOTICIAS_NEGATIVAS = """
SELECT
    periodo,
    nompersona,
    titular,
    descripcion,
    descripcion_3,
    flag_laft,
    nivel_riesgo_not_neg
FROM dbo.noticias_negativas
WHERE numdoc = ?;
"""

SQL_LSB = """
SELECT
    lsb_fecha_carga,
    lsb_nombre_sin_especificar,
    lsb_fecha_envio,
    lsb_entidad_solicitante,
    lsb_delito,
    lsb_grupo1,
    lsb_grupo2,
    descripcion_3,
    flag_laft,
    nivel_riesgo_lsb
FROM dbo.lsb
WHERE lsb_documento_identidad = ?;
"""

SQL_ACTIVIDAD_ECONOMICA = """
SELECT
    tipo_contribuyente,
    nombre_comercial,
    fecha_inscripcion,
    fecha_inicio_actividades,
    estado_contribuyente,
    condicion_contribuyente,
    domicilio_fiscal,
    sistema_emision_comprobante,
    actividad_comercio_exterior,
    sistema_contabilidad,
    actividad_economica
FROM dbo.actividad_economica
WHERE numero_ruc = ?;
"""

SQL_REPRESENTANTES_LEGALES = """
SELECT
    id,
    numero_ruc,
    tipo_documento,
    nro_documento,
    nombre,
    cargo,
    fecha_desde
FROM dbo.representantes_legales
WHERE numero_ruc = ?;
"""

SQL_CONSULTAS = {
    "r1": SQL_RIESGOS,
    "noticias_negativas": SQL_NOTICIAS_NEGATIVAS,
    "levantamiento_secreto_bancario": SQL_LSB,
    "actividad_economica": SQL_ACTIVIDAD_ECONOMICA,
    "representantes_legales": SQL_REPRESENTANTES_LEGALES,
}



def consulta_a_bases(tipo_doc: str, nro_doc: str) -> Dict[str, Any]:
    """
    Orquestador para usar con un LLM:
    - Ejecuta consultas SQL por número de documento.
    - Devuelve un JSON estructurado por fuente, con listas de registros.

    tipo_doc: 'RUC' o 'DNI'
    nro_doc: número de documento (RUC o DNI / FIC-xxxx)
    """

    tipo_doc_normalizado = tipo_doc.upper()

    if tipo_doc_normalizado not in ("RUC", "DNI"):
        return {
            "input": {
                "tipo_doc": tipo_doc,
                "numero_doc": nro_doc,
            },
            "error": "Las únicas opciones para 'tipo_doc' son 'RUC' (Empresa) o 'DNI' (Persona natural)."
        }

    coincidencias: Dict[str, Any] = {}

    for key, sql in SQL_CONSULTAS.items():
        # Regla de negocio: para DNI no tiene sentido devolver actividad económica (que es por RUC)
        if tipo_doc_normalizado == "DNI" and key == "actividad_economica":
            continue

        # Si quisieras omitir representantes para DNI, aquí lo manejarías;
        if tipo_doc_normalizado == "DNI" and key == "representantes_legales":
            continue

        filas: List[Dict[str, Any]] = ejecutar_sql(sql, params=[nro_doc]) or []

        coincidencias[key] = {
            "existe": len(filas) > 0,
            "total_registros": len(filas),
            "registros": filas,
        }

    # Resumen rápido numérico para el LLM
    resumen_numerico = {
        f"total_{key}": data["total_registros"]
        for key, data in coincidencias.items()
    }

    resultado: Dict[str, Any] = {
        "input": {
            "tipo_doc": tipo_doc_normalizado,
            "numero_doc": nro_doc,
        },
        "coincidencias": coincidencias,
        "resumen_numerico": resumen_numerico,
    }

    return resultado


