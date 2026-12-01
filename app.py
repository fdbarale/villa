import streamlit as st
import pandas as pd
from datetime import datetime
from zoneinfo import ZoneInfo
from decimal import Decimal, ROUND_DOWN
import re
import urllib.parsea
from fpdf import FPDF
import os
from supabase import create_client

# --- CONFIGURACIÓN DE PÁGINA ---
st.set_page_config(page_title="Sistema Villa Soñada", layout="wide")

# --- CONSTANTES ---
TZ_AR = ZoneInfo("America/Argentina/Buenos_Aires")
SOCIEDAD = "SOCIEDAD_GASTOS"
UMBRAL_DEUDA = -100          # saldos por debajo de esto se consideran deuda
PUNITORIO = 0.05             # 5% sobre el monto actualizado
PREFIJO_ANULACION = "ANULACIÓN de mov. #"


def ahora():
    """Fecha/hora de Argentina (el servidor de Streamlit Cloud corre en UTC:
    después de las 21 hs ya sería 'mañana')."""
    return datetime.now(TZ_AR).replace(tzinfo=None)


def flash(mensaje):
    """Guarda un mensaje de éxito para mostrarlo después de un st.rerun()."""
    st.session_state["flash"] = mensaje
    st.rerun()


# ---------------------------------------------------------------------------
# 0. ACCESO CON CONTRASEÑA
# ---------------------------------------------------------------------------

def verificar_acceso():
    """Pide una contraseña única (definida en st.secrets['auth']['password'])
    antes de mostrar cualquier dato financiero. No es un sistema de usuarios
    múltiples, es un candado simple para que no cualquiera con el link vea
    o cargue movimientos."""
    if st.session_state.get("autenticado", False):
        return True

    st.title("🔒 Administración Villa Soñada")
    clave_ingresada = st.text_input("Ingresá la contraseña de acceso", type="password")
    if st.button("Entrar"):
        try:
            clave_correcta = st.secrets["auth"]["password"]
        except Exception:
            st.error("❌ No hay contraseña configurada en Secrets (auth.password). Avisá al administrador del sistema.")
            return False
        if clave_ingresada == clave_correcta:
            st.session_state.autenticado = True
            st.rerun()
        else:
            st.error("❌ Contraseña incorrecta.")
    return False


if not verificar_acceso():
    st.stop()

# --- Fuente unicode para los PDF (evita que rompan con caracteres raros) ---
FUENTE_TTF = "DejaVuSans.ttf"
FUENTE_TTF_BOLD = "DejaVuSans-Bold.ttf"
HAY_FUENTE_UNICODE = os.path.exists(FUENTE_TTF)


# ---------------------------------------------------------------------------
# 1. CONEXIÓN A SUPABASE
# ---------------------------------------------------------------------------

@st.cache_resource(ttl=600)
def conectar_supabase():
    try:
        url = st.secrets["supabase"]["url"]
        key = st.secrets["supabase"]["service_role_key"]
        return create_client(url, key)
    except Exception as e:
        st.error(f"❌ Error de Conexión a Supabase: {e}")
        st.stop()


def traer_todo(client, tabla, columnas="*"):
    """Supabase devuelve como máximo 'Max rows' filas por consulta (1000 por
    defecto), aunque se pida .limit(100000). Pedimos de a páginas hasta que
    no venga nada más."""
    filas, desde = [], 0
    while True:
        resp = (
            client.table(tabla).select(columnas)
            .order("id").range(desde, desde + 999).execute()
        )
        if not resp.data:
            return filas
        filas.extend(resp.data)
        desde += len(resp.data)


# ---------------------------------------------------------------------------
# 2. LÓGICA (sin interfaz)
# ---------------------------------------------------------------------------

def prorratear(total, socios):
    """Divide 'total' entre 'socios' en centavos exactos: la suma de las
    cuotas da siempre el total (los centavos que sobran se reparten de a uno)."""
    total = Decimal(str(total)).quantize(Decimal("0.01"))
    n = len(socios)
    base = (total / n).quantize(Decimal("0.01"), rounding=ROUND_DOWN)
    resto = int((total - base * n) * 100)
    return [
        (s, float(base + (Decimal("0.01") if i < resto else Decimal("0"))))
        for i, s in enumerate(socios)
    ]


def id_anulado_por(concepto):
    """Si el concepto es de un reverso, devuelve el id del movimiento original."""
    m = re.match(r"ANULACIÓN de mov\. #(\d+):", str(concepto))
    return int(m.group(1)) if m else None


def ids_anulados(df):
    """Conjunto de ids de movimientos que ya tienen su reverso cargado."""
    if df.empty:
        return set()
    ids = (id_anulado_por(c) for c in df["Concepto"])
    return {i for i in ids if i is not None}


def efecto_en_caja(df, df_completo):
    """Para cada fila de df devuelve cuánto mueve la caja real:
    positivo = entra plata, negativo = sale, 0 = no afecta (cuotas, créditos,
    cargos a vecinos). df_completo se usa para mirar el original de un reverso.

    Reglas:
    - SOCIEDAD_GASTOS / Gasto Real: egreso resta; su reverso (ingreso) suma.
    - Cobro a un vecino (ingreso, no Crédito Especial): suma.
    - Reverso de un cobro (egreso del vecino): resta.
    - Reverso de un cargo a un vecino (ingreso): no afecta caja.
    """
    if df.empty:
        return pd.Series(dtype=float)
    por_id = df_completo.drop_duplicates("id").set_index("id")

    def original_de(row):
        id_orig = id_anulado_por(row["Concepto"])
        if id_orig is not None and id_orig in por_id.index:
            return por_id.loc[id_orig]
        return None

    def efecto(row):
        m = row["Monto"]
        if row["Socio"] == SOCIEDAD:
            if row["Categoria"] == "Gasto Real":
                return -m if row["Tipo"] == "Egreso" else m
            return 0.0
        if row["Categoria"] == "Crédito Especial":
            return 0.0
        es_reverso = id_anulado_por(row["Concepto"]) is not None
        if row["Tipo"] == "Ingreso":
            return 0.0 if es_reverso else m
        # Egreso de un vecino: sólo toca la caja si anula un cobro
        orig = original_de(row)
        if orig is not None and orig["Tipo"] == "Ingreso" and orig["Categoria"] != "Crédito Especial":
            return -m
        return 0.0

    return df.apply(efecto, axis=1).astype(float)


# Operaciones que generan varias filas: (categoría, prefijo del concepto)
FAMILIAS_OPERACION = {
    "general": [("Gasto Real", ""), ("Cuota Parte", "Parte de: ")],
    "credito": [("Gasto Interno", "Crédito Prorrateado: "), ("Cuota Parte", "Gasto: "),
                ("Crédito Especial", "Devolución: ")],
    "grupo": [("Gasto Real", "Adelanto: "), ("Particular", "Cobro: ")],
}


def filas_de_la_operacion(df, fila):
    """Encuentra todas las filas que se cargaron juntas con 'fila' (el gasto de
    la sociedad + las cuotas de cada vecino, etc.). Se reconoce por fecha,
    categoría y concepto. Si no encuentra nada seguro, devuelve sólo la fila."""
    sola = df[df["id"] == fila["id"]]
    concepto = str(fila["Concepto"])
    misma_fecha = df[df["Fecha"] == fila["Fecha"]]

    for familia, partes in FAMILIAS_OPERACION.items():
        for categoria, prefijo in partes:
            if fila["Categoria"] != categoria or not concepto.startswith(prefijo):
                continue
            if prefijo == "" and fila["Socio"] != SOCIEDAD:
                continue
            detalle = concepto[len(prefijo):]
            mask = pd.Series(False, index=misma_fecha.index)
            for cat, pre in partes:
                cond = (misma_fecha["Categoria"] == cat) & (misma_fecha["Concepto"] == f"{pre}{detalle}")
                if pre == "":
                    cond &= misma_fecha["Socio"] == SOCIEDAD
                mask |= cond
            encontradas = misma_fecha[mask]
            if len(encontradas) > 1 and fila["id"] in set(encontradas["id"]):
                return encontradas
    return sola


def normalizar_telefono(raw):
    """Lleva un teléfono argentino al formato de WhatsApp: 549 + 10 dígitos.
    Acepta '02954 15 123456', '+54 9 2954 123456', '2954-123456', etc.
    Devuelve (numero, ok). ok=False si no quedaron 10 dígitos."""
    dig = re.sub(r"\D", "", str(raw or ""))
    if dig.startswith("00"):
        dig = dig[2:]
    if dig.startswith("54"):
        dig = dig[2:]
        if dig.startswith("9"):
            dig = dig[1:]
    if dig.startswith("0"):
        dig = dig[1:]
    if len(dig) == 12:  # tiene el 15 después de la característica
        posiciones = [2] if dig.startswith("11") else [3, 4, 2]
        for p in posiciones:
            if dig[p:p + 2] == "15":
                dig = dig[:p] + dig[p + 2:]
                break
    if not dig:
        return "", False
    return f"549{dig}", len(dig) == 10


# ---------------------------------------------------------------------------
# 3. FUNCIONES DE DATOS
# ---------------------------------------------------------------------------

@st.cache_data(ttl=60)
def cargar_movimientos():
    client = conectar_supabase()
    try:
        df = pd.DataFrame(traer_todo(client, "movimientos"))
        if df.empty:
            return df
        df["Fecha"] = pd.to_datetime(df["fecha"], errors="coerce")
        df = df.dropna(subset=["Fecha"])
        df["Monto"] = pd.to_numeric(df["monto"], errors="coerce").fillna(0)
        df["id"] = df["id"].astype(int)
        df = df.rename(columns={
            "tipo": "Tipo", "categoria": "Categoria",
            "socio": "Socio", "concepto": "Concepto",
        })
        df["Concepto"] = df["Concepto"].fillna("")
        return df
    except Exception as e:
        st.error(f"❌ Error cargando movimientos: {e}")
        return pd.DataFrame()


def obtener_lista_socios():
    """Si no se pueden leer los socios, frena todo: antes devolvía un socio
    ficticio y un gasto general se le prorrateaba entero a él."""
    client = conectar_supabase()
    try:
        resp = client.table("socios").select("*").execute()
        df = pd.DataFrame(resp.data)
    except Exception as e:
        st.error(f"❌ Error cargando socios: {e}. No se puede operar sin la lista de socios.")
        st.stop()
    if df.empty or "nombre" not in df.columns:
        st.error("❌ No hay socios cargados en la tabla 'socios'. Cargalos en Supabase antes de operar.")
        st.stop()
    df = df.rename(columns={"nombre": "Nombre", "telefono": "Telefono"})
    return df["Nombre"].tolist(), df


def guardar_lote_movimientos(lista_filas):
    """lista_filas: lista de [fecha, tipo, categoria, socio, concepto, monto].
    Se insertan todas en una sola llamada: o entran todas o ninguna."""
    client = conectar_supabase()
    filas_dict = [
        {
            "fecha": fecha,
            "tipo": tipo,
            "categoria": categoria,
            "socio": socio,
            "concepto": concepto,
            "monto": round(float(monto), 2),
        }
        for fecha, tipo, categoria, socio, concepto, monto in lista_filas
    ]
    try:
        client.table("movimientos").insert(filas_dict).execute()
        st.cache_data.clear()
        return True
    except Exception as e:
        st.error(f"❌ Error guardando movimientos: {e}. No se guardó nada de este lote.")
        return False


def anular_movimientos(df_filas):
    """Genera el reverso de cada fila (mismo monto, tipo contrario) en un solo lote."""
    hoy = ahora().strftime("%Y-%m-%d")
    reversos = []
    for _, f in df_filas.iterrows():
        tipo_contrario = "Egreso" if f["Tipo"] == "Ingreso" else "Ingreso"
        reversos.append([
            hoy, tipo_contrario, f["Categoria"], f["Socio"],
            f"{PREFIJO_ANULACION}{int(f['id'])}: {f['Concepto']}", f["Monto"],
        ])
    if not reversos:
        return False
    return guardar_lote_movimientos(reversos)


def eliminar_movimientos_definitivo(ids):
    client = conectar_supabase()
    try:
        client.table("movimientos").delete().in_("id", [int(i) for i in ids]).execute()
        st.cache_data.clear()
        return True
    except Exception as e:
        st.error(f"❌ Error borrando movimientos: {e}")
        return False


def guardar_lectura_tecnica(fila):
    client = conectar_supabase()
    hoy, socio, ant, act, cons, pr, tot = fila
    try:
        client.table("lecturas").insert({
            "fecha": hoy, "socio": socio,
            "lectura_ant": ant, "lectura_act": act,
            "consumo": cons, "precio_kwh": pr, "total": tot,
        }).execute()
        return True
    except Exception as e:
        st.error(f"❌ Error guardando lectura: {e}")
        return False


def borrar_lectura(fecha, socio, lectura_act):
    """Deshace una lectura si después falló el cargo en la cuenta del vecino."""
    client = conectar_supabase()
    try:
        (client.table("lecturas").delete()
         .eq("fecha", fecha).eq("socio", socio).eq("lectura_act", lectura_act).execute())
    except Exception as e:
        st.error(f"❌ Quedó una lectura sin su cargo ({socio}, {fecha}). Borrala a mano en Supabase: {e}")


def obtener_ultima_lectura(socio):
    """Devuelve (lectura_act, fecha) de la última lectura del vecino, o (0, None)."""
    client = conectar_supabase()
    try:
        resp = (
            client.table("lecturas")
            .select("lectura_act, fecha")
            .eq("socio", socio)
            .order("fecha", desc=True)
            .limit(1)
            .execute()
        )
        if resp.data:
            return int(resp.data[0]["lectura_act"]), pd.to_datetime(resp.data[0]["fecha"])
        return 0, None
    except Exception as e:
        st.warning(f"⚠️ No pude traer la lectura anterior de {socio}: {e}")
        return 0, None


# --- CONFIGURACIÓN ---
def obtener_configuracion():
    client = conectar_supabase()
    try:
        resp = client.table("configuracion").select("*").execute()
        if not resp.data:
            return {"Precio_KWH": 100.0, "Inflacion_Mensual": 10.0}
        return {row["parametro"]: row["valor"] for row in resp.data}
    except Exception:
        return {"Precio_KWH": 100.0, "Inflacion_Mensual": 10.0}


def guardar_configuracion(precio_kwh, inflacion):
    client = conectar_supabase()
    try:
        client.table("configuracion").upsert([
            {"parametro": "Precio_KWH", "valor": str(precio_kwh)},
            {"parametro": "Inflacion_Mensual", "valor": str(inflacion)},
        ]).execute()
        st.cache_data.clear()
        st.toast("✅ Configuración guardada correctamente")
    except Exception as e:
        st.error(f"❌ Error guardando config: {e}")


# ---------------------------------------------------------------------------
# 4. CLASES PDF
# ---------------------------------------------------------------------------

class PDFBase(FPDF):
    def _preparar_fuente(self):
        if HAY_FUENTE_UNICODE:
            self.add_font("DejaVu", "", FUENTE_TTF)
            if os.path.exists(FUENTE_TTF_BOLD):
                self.add_font("DejaVu", "B", FUENTE_TTF_BOLD)
            else:
                self.add_font("DejaVu", "B", FUENTE_TTF)
            return "DejaVu"
        return "Helvetica"


class PDF(PDFBase):
    def header(self):
        try:
            self.image('logo.png', 10, 8, 30)
        except Exception:
            pass
        fuente = self._preparar_fuente()
        self.set_font(fuente, 'B', 15)
        self.cell(0, 10, 'Administración Villa Soñada', 0, 1, 'C')
        self.set_font(fuente, '', 9)
        self.cell(0, 10, 'Informe Mensual y Estado de Cuentas', 0, 1, 'C')
        self.ln(15)

    def footer(self):
        self.set_y(-15)
        fuente = self._preparar_fuente()
        self.set_font(fuente, '', 8)
        self.cell(0, 10, f'Página {self.page_no()}', 0, 0, 'C')


class ReciboPDF(PDFBase):
    def header(self):
        try:
            self.image('logo.png', 10, 8, 25)
        except Exception:
            pass
        fuente = self._preparar_fuente()
        self.set_font(fuente, 'B', 14)
        self.cell(0, 10, 'Administración Villa Soñada', 0, 1, 'R')
        self.set_font(fuente, 'B', 12)
        self.cell(0, 10, 'RECIBO OFICIAL', 0, 1, 'R')
        self.ln(10)


def generar_recibo_pdf(fecha, socio, monto, concepto):
    pdf = ReciboPDF()
    pdf.add_page()
    fuente = pdf._preparar_fuente()
    pdf.set_font(fuente, size=12)

    pdf.set_fill_color(240, 240, 240)
    pdf.cell(0, 10, f" Fecha: {fecha}", 1, 1, 'L', 1)
    pdf.cell(0, 10, f" Recibimos de: {socio}", 1, 1, 'L')
    pdf.cell(0, 10, f" La cantidad de: ${monto:,.2f}", 1, 1, 'L')
    pdf.cell(0, 10, f" En concepto de: {concepto}", 1, 1, 'L')

    pdf.ln(25)
    pdf.set_font(fuente, size=10)
    pdf.cell(80, 10, "______________________________", 0, 0, 'C')
    pdf.cell(0, 10, "", 0, 1)
    pdf.cell(80, 5, "Firma de la Administración", 0, 1, 'C')

    return bytes(pdf.output())


def generar_pdf_caja(df_mes, df_full, saldo_ini, mes, anio, lista_socios, f_fin):
    pdf = PDF()
    pdf.add_page()
    fuente = pdf._preparar_fuente()
    pdf.set_font(fuente, size=10)

    # 1. CAJA REAL
    pdf.set_font(fuente, 'B', 11)
    pdf.cell(0, 10, f"1. MOVIMIENTOS REALES (CAJA) - {mes}/{anio}", 0, 1)
    pdf.set_font(fuente, size=9)
    pdf.cell(0, 8, f"Saldo Inicial de Caja: ${saldo_ini:,.2f}", 0, 1)

    pdf.set_fill_color(230, 230, 230)
    pdf.cell(20, 8, "Fecha", 1, 0, 'C', 1)
    pdf.cell(90, 8, "Detalle", 1, 0, 'C', 1)
    pdf.cell(25, 8, "Ingreso", 1, 0, 'C', 1)
    pdf.cell(25, 8, "Egreso", 1, 0, 'C', 1)
    pdf.cell(25, 8, "Saldo", 1, 1, 'C', 1)

    saldo = saldo_ini
    tot_ing = 0
    tot_egr = 0

    efectos = efecto_en_caja(df_mes, df_full)
    for i, row in df_mes.iterrows():
        e = efectos.get(i, 0.0)
        if e == 0:
            continue
        ent = e if e > 0 else 0
        sal = -e if e < 0 else 0
        saldo += e
        tot_ing += ent
        tot_egr += sal

        det = str(row["Concepto"])[:45]
        if row["Socio"] != SOCIEDAD and e > 0:
            det = f"Pago: {row['Socio']} ({det})"
        elif row["Socio"] != SOCIEDAD:
            det = f"{row['Socio']}: {det}"

        pdf.cell(20, 8, row["Fecha"].strftime("%d/%m"), 1)
        pdf.cell(90, 8, det[:60], 1)
        pdf.cell(25, 8, f"{ent:,.0f}" if ent > 0 else "-", 1, 0, 'R')
        pdf.cell(25, 8, f"{sal:,.0f}" if sal > 0 else "-", 1, 0, 'R')
        pdf.cell(25, 8, f"{saldo:,.0f}", 1, 1, 'R')

    pdf.ln(5)
    pdf.set_font(fuente, 'B', 10)
    pdf.cell(0, 8, f"TOTAL INGRESOS: ${tot_ing:,.2f} | TOTAL EGRESOS: ${tot_egr:,.2f}", 0, 1)
    pdf.cell(0, 8, f"SALDO CIERRE CAJA: ${saldo:,.2f}", 0, 1)

    # 2. GASTOS INTERNOS Y PRORRATEOS
    df_internos = df_mes[(df_mes["Socio"] == SOCIEDAD) & (df_mes["Categoria"] == "Gasto Interno")]
    if not df_internos.empty:
        pdf.ln(10)
        pdf.set_font(fuente, 'B', 11)
        pdf.cell(0, 10, "2. GASTOS INTERNOS Y PRORRATEOS (No afectan efectivo)", 0, 1)
        pdf.set_font(fuente, size=9)
        pdf.cell(0, 8, "Estos montos fueron divididos y cargados a las cuentas de los vecinos:", 0, 1)

        pdf.set_fill_color(240, 240, 240)
        pdf.cell(25, 8, "Fecha", 1, 0, 'C', 1)
        pdf.cell(115, 8, "Detalle", 1, 0, 'C', 1)
        pdf.cell(50, 8, "Monto Total", 1, 1, 'C', 1)

        for i, row in df_internos.iterrows():
            pdf.cell(25, 8, row["Fecha"].strftime("%d/%m"), 1)
            det = str(row["Concepto"])[:60]
            pdf.cell(115, 8, det, 1)
            signo = "-" if row["Tipo"] == "Ingreso" else ""
            pdf.cell(50, 8, f"{signo}${row['Monto']:,.2f}", 1, 1, 'R')

    # 3. DEUDORES
    pdf.ln(10)
    pdf.set_font(fuente, 'B', 11)
    pdf.cell(0, 10, f"ESTADO DE DEUDAS (Al cierre del mes {mes}/{anio})", 0, 1)
    pdf.set_font(fuente, 'B', 9)
    pdf.set_fill_color(230, 230, 230)
    pdf.cell(70, 8, "Vecino", 1, 0, 'C', 1)
    pdf.cell(40, 8, "Saldo a Favor", 1, 0, 'C', 1)
    pdf.cell(40, 8, "Deuda Total", 1, 1, 'C', 1)
    pdf.set_font(fuente, size=9)

    df_foto_fija = df_full[df_full["Fecha"] < f_fin]

    hay_deuda = False
    for vec in lista_socios:
        m = df_foto_fija[df_foto_fija["Socio"] == vec]
        s_neto = m[m["Tipo"] == "Ingreso"]["Monto"].sum() - m[m["Tipo"] == "Egreso"]["Monto"].sum()

        if s_neto < UMBRAL_DEUDA:
            hay_deuda = True
            pdf.set_text_color(180, 0, 0)
            pdf.cell(70, 8, vec, 1)
            pdf.cell(40, 8, "-", 1, 0, 'C')
            pdf.cell(40, 8, f"${abs(s_neto):,.2f}", 1, 1, 'R')
            pdf.set_text_color(0, 0, 0)

    if not hay_deuda:
        pdf.cell(150, 8, "Sin deudas registradas a esa fecha.", 1, 1, 'C')
    return bytes(pdf.output())


# ---------------------------------------------------------------------------
# 5. INTERFAZ
# ---------------------------------------------------------------------------

st.title("🏡 Administración Villa Soñada")
if "flash" in st.session_state:
    st.success(st.session_state.pop("flash"))

lista_nombres, df_socios_completo = obtener_lista_socios()

# --- SELECTOR DE FECHA ---
st.sidebar.subheader("📅 Período de Trabajo")
mes_selec = st.sidebar.selectbox("Mes", range(1, 13), index=ahora().month - 1)
anio_selec = int(st.sidebar.number_input("Año", value=ahora().year, step=1))

f_ini = datetime(anio_selec, mes_selec, 1)
if mes_selec == 12:
    f_fin = datetime(anio_selec + 1, 1, 1)
else:
    f_fin = datetime(anio_selec, mes_selec + 1, 1)

# Configuración Inicial
config_actual = obtener_configuracion()
PRECIO_KWH = float(config_actual.get('Precio_KWH', 100.0))
INFLACION_MENSUAL = float(config_actual.get('Inflacion_Mensual', 10.0))

# --- MENÚ PRINCIPAL ---
menu = st.sidebar.radio("Menú:", [
    "1. 📝 Cargar Op.",
    "2. ⚡ Luz",
    "3. 📈 Cálculo Intereses",
    "4. ⚖️ Movimientos Especiales",
    "5. 🔍 Cuentas",
    "6. 📲 WhatsApp",
    "7. 📄 PDF",
    "8. ⚙️ Configuración",
    "9. 🛠️ Corregir/Anular"
])

# --- MÓDULO 1: CARGA ---
if menu == "1. 📝 Cargar Op.":
    st.header("Cargar Gastos o Ingresos")

    # Tipo y destino quedan fuera del formulario porque cambian qué campos se muestran
    tipo_op = st.selectbox("Tipo", ["Gasto (Salida)", "Ingreso (Cobro)"])
    if tipo_op == "Ingreso (Cobro)":
        destino = "Particular"
    else:
        modo = st.radio("Destino", ["General (Sociedad)", "Particular (Vecino)"], horizontal=True)
        destino = "Particular" if "Particular" in modo else "General"
        if destino == "General":
            st.info(f"ℹ️ Se divide entre {len(lista_nombres)} socios (salvo que el concepto diga CPE).")

    # El formulario se vacía al guardar: evita cargar dos veces lo mismo
    with st.form("form_carga", clear_on_submit=True):
        c1, c2 = st.columns(2)
        fecha_op = c1.date_input("Fecha", ahora())
        socio = "TODOS"
        if destino == "Particular":
            etiqueta = "¿Quién paga?" if tipo_op == "Ingreso (Cobro)" else "Vecino"
            socio = c2.selectbox(etiqueta, lista_nombres)

        c1, c2 = st.columns(2)
        monto = c1.number_input("Monto ($)", min_value=0.0, step=100.0)
        concepto = c2.text_input("Concepto (Si es cobro físico, incluí la palabra 'efectivo')")
        enviado = st.form_submit_button("💾 CONFIRMAR Y GUARDAR")

    if enviado:
        concepto = concepto.strip()
        if monto <= 0:
            st.error("❌ El monto tiene que ser mayor a cero.")
        elif not concepto:
            st.error("❌ Poné un concepto.")
        else:
            hoy_str = fecha_op.strftime("%Y-%m-%d")
            filas = []

            if destino == "General" and tipo_op == "Gasto (Salida)":
                filas.append([hoy_str, "Egreso", "Gasto Real", SOCIEDAD, concepto, monto])
                if "cpe" in concepto.lower():
                    if guardar_lote_movimientos(filas):
                        flash("✅ Gasto CPE guardado. Se descontó de la Caja pero NO se prorrateó a los vecinos.")
                else:
                    for v, cuota in prorratear(monto, lista_nombres):
                        filas.append([hoy_str, "Egreso", "Cuota Parte", v, f"Parte de: {concepto}", cuota])
                    if guardar_lote_movimientos(filas):
                        flash(f"✅ Gasto General guardado y prorrateado entre {len(lista_nombres)} socios.")
            else:
                tr = "Ingreso" if "Ingreso" in tipo_op else "Egreso"
                filas.append([hoy_str, tr, destino, socio, concepto, monto])
                if guardar_lote_movimientos(filas):
                    if tr == "Ingreso" and "efectivo" in concepto.lower():
                        st.session_state["recibo"] = {
                            "pdf": generar_recibo_pdf(hoy_str, socio, monto, concepto),
                            "archivo": f"Recibo_{socio}_{hoy_str}.pdf",
                            "socio": socio,
                        }
                    flash("✅ Operación guardada.")

    # El recibo queda disponible hasta la próxima carga
    if "recibo" in st.session_state:
        r = st.session_state["recibo"]
        st.info(f"🧾 Pago en efectivo de {r['socio']}: descargá su recibo.")
        st.download_button("🧾 DESCARGAR RECIBO PDF", r["pdf"], file_name=r["archivo"],
                           mime="application/pdf", type="primary")
        if st.button("Listo, ocultar recibo"):
            del st.session_state["recibo"]
            st.rerun()

# --- MÓDULO 2: LUZ ---
elif menu == "2. ⚡ Luz":
    st.header("Carga de Luz")
    st.info(f"Precio del kWh actual: **${PRECIO_KWH}** (Configurado en Menú 8)")

    fecha_luz = st.date_input("Fecha de Registro", ahora())
    socio = st.selectbox("Vecino", lista_nombres)

    # La lectura anterior se trae sola cada vez que cambiás de vecino
    ant_guardada, fecha_ultima = obtener_ultima_lectura(socio)
    if fecha_ultima is not None:
        st.caption(f"Última lectura de {socio}: {ant_guardada} kWh ({fecha_ultima.strftime('%d/%m/%Y')})")
    else:
        st.caption(f"{socio} no tiene lecturas anteriores: cargá la anterior a mano.")

    c1, c2 = st.columns(2)
    ant = c1.number_input("Anterior", min_value=0, value=ant_guardada, step=1, key=f"luz_ant_{socio}")
    act = c2.number_input("Actual", min_value=0, value=ant_guardada, step=1, key=f"luz_act_{socio}")
    pr = PRECIO_KWH

    cons = act - ant
    tot = round(cons * pr, 2)
    c1, c2 = st.columns(2)
    c1.metric("Consumo", f"{cons} kWh")
    c2.metric("A Pagar", f"${tot:,.2f}")

    misma_lectura_mes = (
        fecha_ultima is not None
        and fecha_ultima.year == fecha_luz.year and fecha_ultima.month == fecha_luz.month
    )
    confirmar_repetida = True
    if misma_lectura_mes:
        st.warning(f"⚠️ {socio} ya tiene una lectura cargada este mes ({fecha_ultima.strftime('%d/%m/%Y')}).")
        confirmar_repetida = st.checkbox("Sí, quiero cargar otra lectura este mes")

    if st.button("💾 Guardar Luz"):
        if cons < 0:
            st.error("❌ La lectura actual es menor que la anterior. Revisá los números.")
        elif cons == 0:
            st.error("❌ El consumo da 0. Si es correcto no hace falta cargar nada.")
        elif not confirmar_repetida:
            st.error("❌ Confirmá que querés cargar una segunda lectura este mes.")
        else:
            hoy = fecha_luz.strftime("%Y-%m-%d")
            if guardar_lectura_tecnica([hoy, socio, ant, act, cons, pr, tot]):
                if guardar_lote_movimientos([[hoy, "Egreso", "Luz", socio, f"Luz {cons}kw", tot]]):
                    for k in (f"luz_ant_{socio}", f"luz_act_{socio}"):
                        st.session_state.pop(k, None)
                    flash(f"✅ Luz de {socio} cargada con fecha {hoy}: {cons} kWh, ${tot:,.2f}.")
                else:
                    # que no quede la lectura sin su cargo
                    borrar_lectura(hoy, socio, act)

# --- MÓDULO 3: INTERESES ---
elif menu == "3. 📈 Cálculo Intereses":
    st.header("Actualización de Deuda e Intereses")

    col1, col2 = st.columns(2)
    col1.metric("Inflación Mensual", f"{INFLACION_MENSUAL}%")
    col2.metric("Punitorio Fijo", f"{PUNITORIO * 100:.1f}%")

    df = cargar_movimientos()
    hoy_dt = ahora()

    # ¿Ya se aplicaron intereses este mes? (sin contar los que se anularon)
    ya_aplicados = pd.DataFrame()
    if not df.empty:
        anulados = ids_anulados(df)
        ya_aplicados = df[
            (df["Categoria"] == "Financiero")
            & (df["Fecha"].dt.year == hoy_dt.year) & (df["Fecha"].dt.month == hoy_dt.month)
            & (~df["id"].isin(anulados))
            & (~df["Concepto"].str.startswith(PREFIJO_ANULACION))
        ]
    permitir_repetir = True
    if not ya_aplicados.empty:
        st.error(
            f"⛔ Ya se aplicaron intereses este mes ({len(ya_aplicados)} movimientos, "
            f"el {ya_aplicados['Fecha'].max().strftime('%d/%m/%Y')}). "
            "Si fue un error, anulalos desde el menú 9 y volvé a calcular."
        )
        permitir_repetir = st.checkbox("Entiendo, quiero aplicar intereses otra vez este mes")

    st.markdown("---")
    st.subheader("⚙️ Parámetros del Cálculo")
    st.info("Elegí hasta qué fecha un gasto se considera 'Viejo' (vencido). Para un cierre normal, suele ser el 1ro del mes que estás cobrando.")

    fecha_corte_interes = st.date_input("Fecha de corte para considerar deuda:", datetime(hoy_dt.year, hoy_dt.month, 1))

    if 'filas_intereses' not in st.session_state:
        st.session_state.filas_intereses = []

    st.markdown(f"""
    **Criterio de Cálculo Justo:**
    1. Se suma la deuda de todos los gastos generados **ANTES del {fecha_corte_interes.strftime('%d/%m/%Y')}**.
    2. Se le descuentan **TODOS los pagos o créditos** que el vecino haya hecho hasta hoy.
    3. *No se cobran intereses sobre los gastos posteriores* a la fecha de corte.
    """)

    if st.button("🔍 1. Calcular sobre Saldos Vencidos"):
        filas_temp = []
        hoy = hoy_dt.strftime("%Y-%m-%d")

        st.session_state.filas_intereses = []

        st.write("---")
        st.subheader("Resultados del Cálculo:")
        hay_deuda = False

        for v in lista_nombres:
            m = df[df["Socio"] == v] if not df.empty else df
            if m.empty:
                continue
            ingresos_totales = m[m["Tipo"] == "Ingreso"]["Monto"].sum()
            egresos_viejos = m[(m["Tipo"] == "Egreso") & (m["Fecha"] < pd.to_datetime(fecha_corte_interes))]["Monto"].sum()
            saldo_base_interes = ingresos_totales - egresos_viejos

            if saldo_base_interes < UMBRAL_DEUDA:
                hay_deuda = True
                deuda_vencida = abs(saldo_base_interes)

                monto_inf = deuda_vencida * (INFLACION_MENSUAL / 100)
                subtotal = deuda_vencida + monto_inf
                monto_pun = subtotal * PUNITORIO
                total_recargo = round(monto_inf + monto_pun, 2)

                st.error(f"👤 **{v}**")
                st.write(f"- Deuda Vencida a penalizar: ${deuda_vencida:,.2f}")
                st.write(f"- Inflación ({INFLACION_MENSUAL}%): +${monto_inf:,.2f}")
                st.write(f"- Punitorio ({PUNITORIO * 100:.0f}% s/actualizado): +${monto_pun:,.2f}")
                st.write(f"- **TOTAL A AGREGAR: ${total_recargo:,.2f}**")

                filas_temp.append([
                    hoy, "Egreso", "Financiero", v,
                    f"Ajuste Mora corte {fecha_corte_interes.strftime('%d/%m/%Y')} "
                    f"(Inflación {INFLACION_MENSUAL}% + Punitorio {PUNITORIO * 100:.0f}%)",
                    total_recargo,
                ])
                st.divider()

        if hay_deuda:
            st.session_state.filas_intereses = filas_temp
            st.success("✅ Cálculo realizado. Revisá arriba y confirmá abajo.")
        else:
            st.info("👏 Ningún vecino registra deuda vencida según la fecha de corte.")

    if len(st.session_state.filas_intereses) > 0:
        st.write("---")
        total = sum(f[5] for f in st.session_state.filas_intereses)
        st.warning(f"Se van a generar {len(st.session_state.filas_intereses)} movimientos de ajuste por ${total:,.2f} en total.")

        if st.button("🔥 2. CONFIRMAR Y GUARDAR INTERESES", disabled=not permitir_repetir):
            filas = st.session_state.filas_intereses
            st.session_state.filas_intereses = []   # se vacía antes: un doble clic no duplica
            if guardar_lote_movimientos(filas):
                st.balloons()
                flash("✅ Intereses guardados correctamente en las Cuentas Corrientes.")

# --- MÓDULO 4: ESPECIALES ---
elif menu == "4. ⚖️ Movimientos Especiales":
    st.header("Operaciones Contables Avanzadas")
    tab1, tab2 = st.tabs(["Créditos (Socio presta)", "Gastos a Grupo (Sociedad paga)"])

    with tab1:
        st.subheader("Crédito a Socios")
        with st.form("form_credito", clear_on_submit=True):
            fecha_credito = st.date_input("Fecha del Crédito", ahora(), key="fc_cred")
            socios_acreedores = st.multiselect("¿A quiénes se acredita?", lista_nombres)
            monto_cred = st.number_input("Monto Crédito ($)", min_value=0.0, step=100.0)
            det_cred = st.text_input("Detalle Crédito")
            enviado_cred = st.form_submit_button("Ejecutar Crédito")

        if enviado_cred:
            det_cred = det_cred.strip()
            if not socios_acreedores:
                st.error("❌ Elegí al menos un acreedor.")
            elif monto_cred <= 0:
                st.error("❌ El monto tiene que ser mayor a cero.")
            elif not det_cred:
                st.error("❌ Poné un detalle.")
            else:
                hoy = fecha_credito.strftime("%Y-%m-%d")
                filas = [[hoy, "Egreso", "Gasto Interno", SOCIEDAD, f"Crédito Prorrateado: {det_cred}", monto_cred]]
                for v, cuota in prorratear(monto_cred, lista_nombres):
                    filas.append([hoy, "Egreso", "Cuota Parte", v, f"Gasto: {det_cred}", cuota])
                for acreedor, parte in prorratear(monto_cred, socios_acreedores):
                    filas.append([hoy, "Ingreso", "Crédito Especial", acreedor, f"Devolución: {det_cred}", parte])
                if guardar_lote_movimientos(filas):
                    flash("✅ Crédito registrado correctamente.")

    with tab2:
        st.subheader("Gastos de Grupo")
        with st.form("form_grupo", clear_on_submit=True):
            fecha_grupo = st.date_input("Fecha del Gasto", ahora(), key="fc_gasto")
            socios_deudores = st.multiselect("¿A quiénes se cobra?", lista_nombres)
            monto_gasto = st.number_input("Monto Gasto ($)", min_value=0.0, step=100.0)
            det_gasto = st.text_input("Detalle Gasto")
            enviado_grupo = st.form_submit_button("Ejecutar Cobro")

        if enviado_grupo:
            det_gasto = det_gasto.strip()
            if not socios_deudores:
                st.error("❌ Elegí al menos un deudor.")
            elif monto_gasto <= 0:
                st.error("❌ El monto tiene que ser mayor a cero.")
            elif not det_gasto:
                st.error("❌ Poné un detalle.")
            else:
                hoy = fecha_grupo.strftime("%Y-%m-%d")
                filas = [[hoy, "Egreso", "Gasto Real", SOCIEDAD, f"Adelanto: {det_gasto}", monto_gasto]]
                for deudor, cuota in prorratear(monto_gasto, socios_deudores):
                    filas.append([hoy, "Egreso", "Particular", deudor, f"Cobro: {det_gasto}", cuota])
                if guardar_lote_movimientos(filas):
                    flash("✅ Cobro registrado correctamente.")

# --- MÓDULO 5: CUENTAS ---
elif menu == "5. 🔍 Cuentas":
    st.subheader(f"Movimientos: {mes_selec}/{anio_selec}")
    df = cargar_movimientos()
    if not df.empty:
        vecino = st.selectbox("Vecino", lista_nombres)
        df_v = df[df["Socio"] == vecino]
        mask_ant = df_v["Fecha"] < f_ini
        df_ant = df_v[mask_ant]
        sal_ant = df_ant[df_ant["Tipo"] == "Ingreso"]["Monto"].sum() - df_ant[df_ant["Tipo"] == "Egreso"]["Monto"].sum()
        mask_mes = (df_v["Fecha"] >= f_ini) & (df_v["Fecha"] < f_fin)
        df_mes = df_v[mask_mes].sort_values("Fecha")
        ing = df_mes[df_mes["Tipo"] == "Ingreso"]["Monto"].sum()
        egr = df_mes[df_mes["Tipo"] == "Egreso"]["Monto"].sum()
        sal_fin = sal_ant + ing - egr
        c1, c2, c3 = st.columns(3)
        c1.metric("Saldo Anterior", f"${sal_ant:,.2f}")
        c2.metric("Movimientos Mes", f"${ing - egr:,.2f}")
        c3.metric("Saldo Cierre", f"${sal_fin:,.2f}", delta_color="normal" if sal_fin >= 0 else "inverse")
        st.dataframe(df_mes[["Fecha", "Concepto", "Tipo", "Monto"]], use_container_width=True)
    else:
        st.info("Todavía no hay movimientos cargados.")

# --- MÓDULO 6: WHATSAPP ---
elif menu == "6. 📲 WhatsApp":
    st.header("Enviar Resumen por WhatsApp")
    df = cargar_movimientos()

    if not df.empty:
        vecino = st.selectbox("Vecino", lista_nombres)
        df_v = df[df["Socio"] == vecino]
        mask_ant = df_v["Fecha"] < f_ini
        sal_ant = df_v[mask_ant & (df_v["Tipo"] == "Ingreso")]["Monto"].sum() - df_v[mask_ant & (df_v["Tipo"] == "Egreso")]["Monto"].sum()
        mask_mes = (df_v["Fecha"] >= f_ini) & (df_v["Fecha"] < f_fin)
        df_mes = df_v[mask_mes].sort_values("Fecha")

        txt = f"*RESUMEN {mes_selec}/{anio_selec}*\nVecino: {vecino}\n"
        txt += f"Saldo Anterior: ${sal_ant:,.2f}\n----------------\n"

        sal_temp = sal_ant
        for i, r in df_mes.iterrows():
            sig = "+" if r["Tipo"] == "Ingreso" else "-"
            m = r["Monto"]
            if r["Tipo"] == "Ingreso":
                sal_temp += m
            else:
                sal_temp -= m

            concepto_crudo = str(r['Concepto'])
            if ":" in concepto_crudo:
                concepto_limpio = concepto_crudo.split(":", 1)[1].strip()
            else:
                concepto_limpio = concepto_crudo.strip()

            concepto_corto = concepto_limpio[:18]
            txt += f"{r['Fecha'].strftime('%d/%m')} {concepto_corto}: {sig}${m:,.0f}\n"

        txt += f"----------------\n*SALDO FINAL: ${sal_temp:,.2f}*"

        tel_final, tel_ok = "", False
        s = df_socios_completo[df_socios_completo["Nombre"] == vecino]
        if not s.empty and "Telefono" in s.columns:
            tel_final, tel_ok = normalizar_telefono(s.iloc[0]["Telefono"])

        if not tel_final:
            st.error("No se pudo generar el enlace: este vecino no tiene teléfono cargado en la tabla Socios.")
        else:
            if not tel_ok:
                st.warning(f"⚠️ El número quedó como {tel_final} y no parece válido. Revisalo en la tabla Socios.")
            link = f"https://wa.me/{tel_final}?text={urllib.parse.quote(txt)}"
            st.success(f"Número detectado: {tel_final}")
            st.markdown(f"### 👉 [ENVIAR WHATSAPP AHORA]({link})")
    else:
        st.info("Todavía no hay movimientos cargados.")

# --- MÓDULO 7: PDF ---
elif menu == "7. 📄 PDF":
    st.header(f"Informe Financiero: {mes_selec}/{anio_selec}")
    df = cargar_movimientos()
    if df.empty:
        st.info("Todavía no hay movimientos cargados.")
    elif st.button("🖨️ Generar PDF"):
        # Mismo criterio de caja para el saldo inicial y para el detalle del mes
        efectos = efecto_en_caja(df, df)
        sal_ini = efectos[df["Fecha"] < f_ini].sum()

        mask_mes = (df["Fecha"] >= f_ini) & (df["Fecha"] < f_fin)
        df_mes_completo = df[mask_mes].sort_values("Fecha")

        pdf_data = generar_pdf_caja(df_mes_completo, df, sal_ini, mes_selec, anio_selec, lista_nombres, f_fin)
        st.download_button("📥 DESCARGAR PDF", pdf_data,
                           file_name=f"Informe_Villa_{mes_selec}_{anio_selec}.pdf",
                           mime="application/pdf", type="primary")

# --- MÓDULO 8: CONFIGURACIÓN ---
elif menu == "8. ⚙️ Configuración":
    st.header("Configuración de Valores")
    st.info("Estos valores quedan guardados para todo el sistema.")

    c1, c2 = st.columns(2)
    new_kwh = c1.number_input("Precio del kWh ($)", value=PRECIO_KWH, step=0.5)
    new_inf = c2.number_input("Inflación Mensual (%)", value=INFLACION_MENSUAL, step=0.1)

    st.write("---")
    st.write("**Resumen de Intereses:**")
    st.write(f"- Inflación Base: {new_inf}%")
    st.write(f"- Punitorio Fijo: {PUNITORIO * 100:.1f}%")
    st.write(f"- **Total Aplicable:** Inflación + {PUNITORIO * 100:.0f}% sobre el total actualizado.")

    if st.button("💾 Guardar Nueva Configuración"):
        guardar_configuracion(new_kwh, new_inf)
        st.rerun()

# --- MÓDULO 9: CORREGIR / ANULAR ---
elif menu == "9. 🛠️ Corregir/Anular":
    st.header("Corregir o Anular un Movimiento")
    st.info(
        "Por regla general usá **'Anular'**: genera un movimiento contrario "
        "(mismo monto, signo opuesto) y deja rastro del original — así el "
        "historial nunca queda incompleto. Usá **'Borrar definitivo'** sólo "
        "para cargas de prueba o errores obvios que nadie más vio todavía."
    )

    df = cargar_movimientos()
    if df.empty:
        st.info("Todavía no hay movimientos cargados.")
    else:
        anulados = ids_anulados(df)
        vecino_corr = st.selectbox("Filtrar por vecino/categoría", ["TODOS"] + lista_nombres + [SOCIEDAD])
        df_filtrado = df if vecino_corr == "TODOS" else df[df["Socio"] == vecino_corr]
        df_filtrado = df_filtrado.sort_values(["Fecha", "id"], ascending=False).head(50)

        if df_filtrado.empty:
            st.warning("No hay movimientos para ese filtro.")
        else:
            def etiqueta(r):
                marca = " [ANULADO]" if r["id"] in anulados else ""
                return (f"#{r['id']} | {r['Fecha'].strftime('%d/%m/%Y')} | {r['Socio']} | "
                        f"{r['Concepto']} | ${r['Monto']:,.2f} ({r['Tipo']}){marca}")

            opciones = {etiqueta(r): r for _, r in df_filtrado.iterrows()}
            seleccion = st.selectbox("Elegí el movimiento", list(opciones.keys()))
            fila_sel = opciones[seleccion]
            id_sel = int(fila_sel["id"])

            st.write("---")
            st.write(f"**Fecha:** {fila_sel['Fecha'].strftime('%d/%m/%Y')}")
            st.write(f"**Socio:** {fila_sel['Socio']}")
            st.write(f"**Categoría:** {fila_sel['Categoria']}")
            st.write(f"**Concepto:** {fila_sel['Concepto']}")
            st.write(f"**Monto:** ${fila_sel['Monto']:,.2f} ({fila_sel['Tipo']})")

            # Si el movimiento es parte de un gasto prorrateado/crédito/gasto de grupo,
            # se ofrece corregir la operación entera (si no, quedan cuotas colgadas)
            operacion = filas_de_la_operacion(df, fila_sel)
            objetivo = df[df["id"] == id_sel]
            if len(operacion) > 1:
                st.warning(f"Este movimiento se cargó junto con otros {len(operacion) - 1} (cuotas, créditos o cobros).")
                alcance = st.radio(
                    "¿Qué querés corregir?",
                    [f"Toda la operación ({len(operacion)} movimientos)", "Sólo este movimiento"],
                )
                if alcance.startswith("Toda"):
                    objetivo = operacion
                with st.expander("Ver los movimientos de la operación"):
                    st.dataframe(operacion[["id", "Fecha", "Socio", "Categoria", "Concepto", "Tipo", "Monto"]],
                                 use_container_width=True, hide_index=True)

            es_reverso = objetivo["Concepto"].str.startswith(PREFIJO_ANULACION)
            ya_anulado = objetivo["id"].isin(anulados)
            pendientes = objetivo[~es_reverso & ~ya_anulado]

            c1, c2 = st.columns(2)
            with c1:
                st.subheader("↩️ Anular (recomendado)")
                if id_anulado_por(fila_sel["Concepto"]) is not None:
                    st.info("Este movimiento ya es una anulación. Si estuvo mal, borralo definitivamente.")
                elif pendientes.empty:
                    st.info("Ya está anulado.")
                else:
                    if ya_anulado.any():
                        st.caption(f"{int(ya_anulado.sum())} de estos movimientos ya estaban anulados y se saltean.")
                    if st.button(f"Generar reverso ({len(pendientes)} mov.)"):
                        if anular_movimientos(pendientes):
                            flash(f"✅ Se generaron {len(pendientes)} movimientos contrarios. Los originales quedan en el historial.")

            with c2:
                st.subheader("🗑️ Borrado definitivo")
                if ya_anulado.any():
                    st.caption("⚠️ Algunos ya tienen su reverso cargado: si los borrás, borrá también el reverso.")
                confirmacion = st.text_input("Escribí BORRAR para confirmar", key="confirmar_borrado")
                if st.button(f"Borrar definitivamente ({len(objetivo)} mov.)", type="secondary"):
                    if confirmacion.strip().upper() != "BORRAR":
                        st.error("❌ Tenés que escribir BORRAR para confirmar.")
                    elif eliminar_movimientos_definitivo(objetivo["id"].tolist()):
                        flash(f"✅ {len(objetivo)} movimiento(s) borrado(s) definitivamente.")
