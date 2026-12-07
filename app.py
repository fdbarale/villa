import streamlit as st
import pandas as pd
from datetime import datetime
from zoneinfo import ZoneInfo
from decimal import Decimal, ROUND_DOWN
import re
from functools import partial
import urllib.parse
from fpdf import FPDF
import os
from supabase import create_client

from migracion import panel_migracion

# --- CONFIGURACIÓN DE PÁGINA ---
st.set_page_config(page_title="Sistema Villa Soñada", layout="wide")

# --- CONSTANTES ---
TZ_AR = ZoneInfo("America/Argentina/Buenos_Aires")
SOCIEDAD = "SOCIEDAD_GASTOS"
UMBRAL_DEUDA = -100          # saldos por debajo de esto se consideran deuda
PUNITORIO = 0.05             # 5% sobre el monto actualizado

TIPOS_OP = {
    "gasto_general": "Gasto general",
    "gasto_particular": "Cargo a vecino",
    "cobro": "Cobro",
    "luz": "Luz",
    "interes": "Intereses",
    "credito": "Crédito de socio",
    "gasto_grupo": "Gasto de grupo",
    "anulacion": "Anulación",
    "otro": "Otro",
}
NOMBRES_MES = ["Enero", "Febrero", "Marzo", "Abril", "Mayo", "Junio", "Julio",
               "Agosto", "Septiembre", "Octubre", "Noviembre", "Diciembre"]
MEDIOS_PAGO = {"Efectivo": "efectivo", "Transferencia": "transferencia", "Otro": "otro"}


def ahora():
    """Fecha/hora de Argentina (Streamlit Cloud corre en UTC)."""
    return datetime.now(TZ_AR).replace(tzinfo=None)


def flash(mensaje):
    """Mensaje de éxito que sobrevive al st.rerun()."""
    st.session_state["flash"] = mensaje
    st.rerun()


def texto_error(e):
    """Saca el mensaje legible de un error de Supabase/Postgres."""
    return getattr(e, "message", None) or str(e)


# ---------------------------------------------------------------------------
# 0. ACCESO CON CONTRASEÑA
# ---------------------------------------------------------------------------

def verificar_acceso():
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


def traer_todo(client, tabla, columnas="*", orden=("id",)):
    """Supabase corta en 'Max rows' filas por consulta: se pide por páginas."""
    filas, desde = [], 0
    while True:
        consulta = client.table(tabla).select(columnas)
        for col in orden:
            consulta = consulta.order(col)
        resp = consulta.range(desde, desde + 999).execute()
        if not resp.data:
            return filas
        filas.extend(resp.data)
        desde += len(resp.data)


# ---------------------------------------------------------------------------
# 2. LÓGICA (sin interfaz)
# ---------------------------------------------------------------------------

def prorratear(total, socios):
    """Divide en centavos exactos: la suma de las cuotas da siempre el total."""
    total = Decimal(str(total)).quantize(Decimal("0.01"))
    n = len(socios)
    base = (total / n).quantize(Decimal("0.01"), rounding=ROUND_DOWN)
    resto = int((total - base * n) * 100)
    return [
        (s, float(base + (Decimal("0.01") if i < resto else Decimal("0"))))
        for i, s in enumerate(socios)
    ]


def mov(tipo, categoria, socio, concepto, monto):
    return {"tipo": tipo, "categoria": categoria, "socio": socio,
            "concepto": concepto, "monto": round(float(monto), 2)}


def operacion(fecha, tipo, concepto, monto_total, caja=0, socio=None, prorratea=False, medio_pago=None):
    return {"fecha": fecha, "tipo": tipo, "concepto": concepto, "socio": socio,
            "monto_total": round(float(monto_total), 2), "caja": caja,
            "prorratea": prorratea, "medio_pago": medio_pago}


def normalizar_telefono(raw):
    """Teléfono argentino → formato WhatsApp (549 + 10 dígitos). (numero, ok)"""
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


FACTOR_CONSUMO_ALTO = 3     # avisa si el consumo supera 3 veces el promedio del vecino


def armar_base_planilla(socios, df_lecturas):
    """Una fila por vecino con su última lectura y su consumo promedio
    (últimas 6 lecturas), lista para completar la columna 'Actual'."""
    filas = []
    for s in socios:
        hist = df_lecturas[df_lecturas["socio"] == s] if not df_lecturas.empty else df_lecturas
        if hist is not None and not hist.empty:
            ult = hist.iloc[-1]
            filas.append({"Vecino": s, "Última lectura": ult["Fecha"].strftime("%d/%m/%Y"),
                          "Anterior": float(ult["lectura_act"]), "Actual": None,
                          "Promedio": float(hist["consumo"].tail(6).mean())})
        else:
            filas.append({"Vecino": s, "Última lectura": "—", "Anterior": None,
                          "Actual": None, "Promedio": None})
    df = pd.DataFrame(filas, columns=["Vecino", "Última lectura", "Anterior", "Actual", "Promedio"])
    for c in ("Anterior", "Actual", "Promedio"):
        df[c] = pd.to_numeric(df[c], errors="coerce").astype(float)
    return df


def evaluar_planilla_luz(editado, fecha, precio):
    """Calcula consumo e importe de cada fila completada y la clasifica:
    'ok', 'aviso' (se guarda sólo si se confirma), 'error' (no se guarda) o
    'vacio' (no se cargó lectura)."""
    res = []
    for _, r in editado.iterrows():
        fila = {"Vecino": r["Vecino"], "Anterior": r["Anterior"], "Actual": r["Actual"],
                "Consumo": None, "A pagar": None, "Estado": "", "nivel": "vacio"}
        if pd.isna(r["Actual"]):
            res.append(fila)
            continue
        if pd.isna(r["Anterior"]):
            fila.update(Estado="❌ Falta la lectura anterior (primera vez de este vecino)", nivel="error")
            res.append(fila)
            continue
        cons = int(r["Actual"]) - int(r["Anterior"])
        fila["Consumo"] = cons
        if cons < 0:
            fila.update(Estado="❌ La actual es menor que la anterior", nivel="error")
        elif cons == 0:
            fila.update(Estado="❌ Consumo 0: si es correcto, dejá la fila vacía", nivel="error")
        else:
            fila["A pagar"] = round(cons * precio, 2)
            avisos = []
            if r["Última lectura"] not in ("—", None):
                f_ult = datetime.strptime(r["Última lectura"], "%d/%m/%Y")
                if f_ult.year == fecha.year and f_ult.month == fecha.month:
                    avisos.append(f"ya tiene lectura este mes ({r['Última lectura']})")
            prom = r.get("Promedio")
            if pd.notna(prom) and prom > 0 and cons > FACTOR_CONSUMO_ALTO * prom:
                avisos.append(f"consumo muy alto (promedio {prom:.0f} kWh)")
            if avisos:
                fila.update(Estado="⚠️ " + "; ".join(avisos), nivel="aviso")
            else:
                fila.update(Estado="✅ OK", nivel="ok")
        res.append(fila)
    return pd.DataFrame(res)


def limite_cierre(df_cierres):
    """Primer día habilitado para cargar (el mes siguiente al último cerrado)."""
    if df_cierres.empty:
        return None
    cerrados = df_cierres[df_cierres["cerrado_en"].notna()]
    if cerrados.empty:
        return None
    ult = cerrados["periodo"].max()
    return datetime(ult.year + (ult.month == 12), ult.month % 12 + 1, 1)


# ---------------------------------------------------------------------------
# 3. DATOS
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
        df["operacion_id"] = pd.to_numeric(df.get("operacion_id"), errors="coerce").astype("Int64")
        df = df.rename(columns={
            "tipo": "Tipo", "categoria": "Categoria",
            "socio": "Socio", "concepto": "Concepto",
        })
        df["Concepto"] = df["Concepto"].fillna("")
        return df
    except Exception as e:
        st.error(f"❌ Error cargando movimientos: {e}")
        return pd.DataFrame()


COLUMNAS_OPS = ["id", "fecha", "tipo", "concepto", "socio", "monto_total", "caja",
                "prorratea", "medio_pago", "recibo_nro", "anula_a", "creado_en"]


@st.cache_data(ttl=60)
def cargar_operaciones():
    client = conectar_supabase()
    df = pd.DataFrame(traer_todo(client, "operaciones"))
    if df.empty:
        df = pd.DataFrame(columns=COLUMNAS_OPS)
    df["Fecha"] = pd.to_datetime(df["fecha"], errors="coerce")
    df["id"] = df["id"].astype(int)
    df["monto_total"] = pd.to_numeric(df["monto_total"], errors="coerce").fillna(0)
    df["caja"] = pd.to_numeric(df["caja"], errors="coerce").fillna(0).astype(int)
    df["importe_caja"] = df["caja"] * df["monto_total"]
    anuladas = set(pd.to_numeric(df["anula_a"], errors="coerce").dropna().astype(int))
    df["anulada"] = df["id"].isin(anuladas)
    return df.sort_values(["Fecha", "id"])


@st.cache_data(ttl=60)
def cargar_cierres():
    client = conectar_supabase()
    df = pd.DataFrame(client.table("cierres").select("*").execute().data)
    if df.empty:
        return pd.DataFrame(columns=["periodo", "cerrado_en"])
    df["periodo"] = pd.to_datetime(df["periodo"])
    return df.sort_values("periodo")


def obtener_lista_socios():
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


@st.cache_data(ttl=60)
def cargar_lecturas():
    client = conectar_supabase()
    df = pd.DataFrame(traer_todo(client, "lecturas", orden=("fecha", "socio")))
    if df.empty:
        return pd.DataFrame(columns=["socio", "Fecha", "lectura_act", "consumo"])
    df["Fecha"] = pd.to_datetime(df["fecha"], errors="coerce")
    df["lectura_act"] = pd.to_numeric(df["lectura_act"], errors="coerce")
    df["consumo"] = pd.to_numeric(df["consumo"], errors="coerce")
    return df.dropna(subset=["Fecha"]).sort_values("Fecha", kind="stable")


def registrar_sin_mostrar(op, movs, lectura=None):
    """Como registrar(), pero devuelve (resultado, error) sin mostrar nada."""
    client = conectar_supabase()
    try:
        r = client.rpc("registrar_operacion", {"p_op": op, "p_movs": movs, "p_lectura": lectura}).execute()
        st.cache_data.clear()
        return r.data, None
    except Exception as e:
        return None, texto_error(e)


def registrar(op, movs, lectura=None):
    """Guarda una operación con todos sus movimientos en una sola transacción.
    Devuelve {'id', 'recibo_nro'} o None si falló (y muestra el motivo)."""
    res, err = registrar_sin_mostrar(op, movs, lectura)
    if err:
        st.error(f"❌ No se guardó nada: {err}")
    return res


def anular_operacion(op_id):
    client = conectar_supabase()
    try:
        r = client.rpc("anular_operacion", {"p_op": int(op_id), "p_fecha": ahora().strftime("%Y-%m-%d")}).execute()
        st.cache_data.clear()
        return r.data
    except Exception as e:
        st.error(f"❌ {texto_error(e)}")
        return None


def cambiar_fecha_operacion(op_id, nueva_fecha):
    client = conectar_supabase()
    try:
        client.rpc("cambiar_fecha_operacion",
                   {"p_op": int(op_id), "p_fecha": nueva_fecha.strftime("%Y-%m-%d")}).execute()
        st.cache_data.clear()
        return True
    except Exception as e:
        st.error(f"❌ {texto_error(e)}")
        return False


def eliminar_operacion(op_id):
    client = conectar_supabase()
    try:
        client.rpc("eliminar_operacion", {"p_op": int(op_id)}).execute()
        st.cache_data.clear()
        return True
    except Exception as e:
        st.error(f"❌ {texto_error(e)}")
        return False


def obtener_ultima_lectura(socio):
    """(lectura_act, fecha) de la última lectura del vecino, o (0, None)."""
    client = conectar_supabase()
    try:
        resp = (
            client.table("lecturas").select("lectura_act, fecha")
            .eq("socio", socio).order("fecha", desc=True).limit(1).execute()
        )
        if resp.data:
            return int(float(resp.data[0]["lectura_act"])), pd.to_datetime(resp.data[0]["fecha"])
        return 0, None
    except Exception as e:
        st.warning(f"⚠️ No pude traer la lectura anterior de {socio}: {e}")
        return 0, None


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


def cerrar_mes(f_ini):
    client = conectar_supabase()
    client.table("cierres").upsert({"periodo": f_ini.strftime("%Y-%m-%d"),
                                    "cerrado_en": datetime.now(TZ_AR).isoformat()}).execute()
    st.cache_data.clear()


def reabrir_mes(periodo):
    client = conectar_supabase()
    client.table("cierres").update({"cerrado_en": None}).eq("periodo", periodo.strftime("%Y-%m-%d")).execute()
    st.cache_data.clear()


# ---------------------------------------------------------------------------
# 4. PDF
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


def generar_recibo_pdf(fecha, socio, monto, concepto, nro=None, medio="Efectivo"):
    pdf = ReciboPDF()
    pdf.add_page()
    fuente = pdf._preparar_fuente()
    pdf.set_font(fuente, size=12)

    pdf.set_fill_color(240, 240, 240)
    if nro:
        pdf.set_font(fuente, 'B', 12)
        pdf.cell(0, 10, f" Recibo Nº {int(nro):06d}", 1, 1, 'L', 1)
        pdf.set_font(fuente, size=12)
    pdf.cell(0, 10, f" Fecha: {fecha}", 1, 1, 'L')
    pdf.cell(0, 10, f" Recibimos de: {socio}", 1, 1, 'L')
    pdf.cell(0, 10, f" La cantidad de: ${monto:,.2f}", 1, 1, 'L')
    pdf.cell(0, 10, f" En concepto de: {concepto}", 1, 1, 'L')
    pdf.cell(0, 10, f" Medio de pago: {medio}", 1, 1, 'L')

    pdf.ln(25)
    pdf.set_font(fuente, size=10)
    pdf.cell(80, 10, "______________________________", 0, 0, 'C')
    pdf.cell(0, 10, "", 0, 1)
    pdf.cell(80, 5, "Firma de la Administración", 0, 1, 'C')

    return bytes(pdf.output())


def detalle_caja(op):
    concepto = str(op["concepto"])
    if op["tipo"] == "cobro":
        return f"Pago: {op['socio']} ({concepto})"
    if op["socio"]:
        return f"{op['socio']}: {concepto}"
    return concepto


def generar_pdf_caja(ops_mes, df_movs, saldo_ini, mes, anio, lista_socios, f_fin):
    pdf = PDF()
    pdf.add_page()
    fuente = pdf._preparar_fuente()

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

    saldo, tot_ing, tot_egr = saldo_ini, 0, 0
    for _, op in ops_mes[ops_mes["caja"] != 0].iterrows():
        e = op["importe_caja"]
        ent, sal = (e, 0) if e > 0 else (0, -e)
        saldo += e
        tot_ing += ent
        tot_egr += sal
        pdf.cell(20, 8, op["Fecha"].strftime("%d/%m"), 1)
        pdf.cell(90, 8, detalle_caja(op)[:58], 1)
        pdf.cell(25, 8, f"{ent:,.0f}" if ent > 0 else "-", 1, 0, 'R')
        pdf.cell(25, 8, f"{sal:,.0f}" if sal > 0 else "-", 1, 0, 'R')
        pdf.cell(25, 8, f"{saldo:,.0f}", 1, 1, 'R')

    pdf.ln(5)
    pdf.set_font(fuente, 'B', 10)
    pdf.cell(0, 8, f"TOTAL INGRESOS: ${tot_ing:,.2f} | TOTAL EGRESOS: ${tot_egr:,.2f}", 0, 1)
    pdf.cell(0, 8, f"SALDO CIERRE CAJA: ${saldo:,.2f}", 0, 1)

    # 2. CRÉDITOS DE SOCIOS (no afectan efectivo)
    creditos = ops_mes[ops_mes["tipo"] == "credito"]
    if not creditos.empty:
        pdf.ln(10)
        pdf.set_font(fuente, 'B', 11)
        pdf.cell(0, 10, "2. GASTOS INTERNOS Y PRORRATEOS (No afectan efectivo)", 0, 1)
        pdf.set_font(fuente, size=9)
        pdf.cell(0, 8, "Estos montos fueron divididos y cargados a las cuentas de los vecinos:", 0, 1)

        pdf.set_fill_color(240, 240, 240)
        pdf.cell(25, 8, "Fecha", 1, 0, 'C', 1)
        pdf.cell(115, 8, "Detalle", 1, 0, 'C', 1)
        pdf.cell(50, 8, "Monto Total", 1, 1, 'C', 1)
        for _, op in creditos.iterrows():
            det = str(op["concepto"])[:55] + (" (ANULADO)" if op["anulada"] else "")
            pdf.cell(25, 8, op["Fecha"].strftime("%d/%m"), 1)
            pdf.cell(115, 8, det, 1)
            pdf.cell(50, 8, f"${op['monto_total']:,.2f}", 1, 1, 'R')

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

    df_foto_fija = df_movs[df_movs["Fecha"] < f_fin]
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
# 5. CONTROL DE ESTADO DE LA BASE
# ---------------------------------------------------------------------------

st.title("🏡 Administración Villa Soñada")
if "flash" in st.session_state:
    st.success(st.session_state.pop("flash"))

if not st.session_state.get("base_lista"):
    client = conectar_supabase()
    try:
        client.table("operaciones").select("id").limit(1).execute()
    except Exception:
        st.error("❌ Falta preparar la base: corré el archivo **migracion_01_operaciones.sql** "
                 "en Supabase → SQL Editor y recargá esta página.")
        st.stop()
    pendientes = (
        client.table("movimientos").select("id", count="exact")
        .is_("operacion_id", "null").limit(1).execute().count or 0
    )
    if pendientes > 0:
        df_full = cargar_movimientos()
        panel_migracion(client, df_full[df_full["operacion_id"].isna()], df_full)
        st.stop()
    st.session_state["base_lista"] = True

lista_nombres, df_socios_completo = obtener_lista_socios()
df_cierres = cargar_cierres()
LIMITE = limite_cierre(df_cierres)

# --- SELECTOR DE FECHA ---
st.sidebar.subheader("📅 Período de Trabajo")
mes_selec = st.sidebar.selectbox("Mes", range(1, 13), index=ahora().month - 1)
anio_selec = int(st.sidebar.number_input("Año", value=ahora().year, step=1))
if LIMITE:
    st.sidebar.caption(f"🔒 Cerrado hasta {(LIMITE - pd.Timedelta(days=1)).strftime('%m/%Y')}")

f_ini = datetime(anio_selec, mes_selec, 1)
f_fin = datetime(anio_selec + (mes_selec == 12), mes_selec % 12 + 1, 1)

config_actual = obtener_configuracion()
PRECIO_KWH = float(config_actual.get('Precio_KWH', 100.0))
INFLACION_MENSUAL = float(config_actual.get('Inflacion_Mensual', 10.0))

menu = st.sidebar.radio("Menú:", [
    "1. 📝 Cargar Op.",
    "2. ⚡ Luz",
    "3. 📈 Cálculo Intereses",
    "4. ⚖️ Movimientos Especiales",
    "5. 🔍 Cuentas",
    "6. 📲 WhatsApp",
    "7. 📄 PDF y Cierre",
    "8. ⚙️ Configuración",
    "9. 🛠️ Corregir/Anular"
])


def mostrar_recibo_pendiente():
    if "recibo" in st.session_state:
        r = st.session_state["recibo"]
        st.info(f"🧾 Recibo Nº {r['nro']:06d} de {r['socio']} listo para descargar.")
        st.download_button("🧾 DESCARGAR RECIBO PDF", r["pdf"], file_name=r["archivo"],
                           mime="application/pdf", type="primary")
        if st.button("Listo, ocultar recibo"):
            del st.session_state["recibo"]
            st.rerun()


def preparar_recibo(op_id_o_dict):
    """Guarda en sesión el PDF del recibo de un cobro en efectivo."""
    o = op_id_o_dict
    fecha = o["fecha"] if isinstance(o["fecha"], str) else o["fecha"].strftime("%Y-%m-%d")
    st.session_state["recibo"] = {
        "pdf": generar_recibo_pdf(fecha, o["socio"], float(o["monto_total"]), o["concepto"], o["recibo_nro"]),
        "archivo": f"Recibo_{int(o['recibo_nro']):06d}_{o['socio']}.pdf",
        "socio": o["socio"], "nro": int(o["recibo_nro"]),
    }


# ---------------------------------------------------------------------------
# 6. GUARDADO CON CONFIRMACIÓN DE FECHA
# ---------------------------------------------------------------------------
# Cada guardar_* recibe la fecha elegida en el cartel y devuelve
# (mensaje_ok, error, se_guardo_algo).

def fmt_fecha(d):
    return d.strftime("%d/%m/%Y")


def ultimo_dia_mes_anterior(d=None):
    d = d or ahora().date()
    return (datetime(d.year, d.month, 1) - pd.Timedelta(days=1)).date()


def guardar_gasto_general(fecha, monto, concepto, prorratea, socios):
    movs = [mov("Egreso", "Gasto Real", SOCIEDAD, concepto, monto)]
    if prorratea:
        movs += [mov("Egreso", "Cuota Parte", v, f"Parte de: {concepto}", c) for v, c in prorratear(monto, socios)]
    op = operacion(fecha.strftime("%Y-%m-%d"), "gasto_general", concepto, monto, caja=-1, prorratea=prorratea)
    _, err = registrar_sin_mostrar(op, movs)
    if err:
        return None, err, False
    detalle = f"prorrateado en {len(socios)} cuotas" if prorratea else "descontado de la caja, sin prorratear"
    return f"✅ Gasto guardado con fecha {fmt_fecha(fecha)} ({detalle}).", None, True


def guardar_cargo(fecha, socio, monto, concepto):
    op = operacion(fecha.strftime("%Y-%m-%d"), "gasto_particular", concepto, monto, socio=socio)
    _, err = registrar_sin_mostrar(op, [mov("Egreso", "Particular", socio, concepto, monto)])
    if err:
        return None, err, False
    return f"✅ Cargo de ${monto:,.2f} a {socio} guardado con fecha {fmt_fecha(fecha)}.", None, True


def guardar_cobro(fecha, socio, monto, concepto, medio):
    op = operacion(fecha.strftime("%Y-%m-%d"), "cobro", concepto, monto, caja=1, socio=socio, medio_pago=medio)
    res, err = registrar_sin_mostrar(op, [mov("Ingreso", "Particular", socio, concepto, monto)])
    if err:
        return None, err, False
    if res and res.get("recibo_nro"):
        preparar_recibo({**op, "recibo_nro": res["recibo_nro"]})
    return f"✅ Cobro de ${monto:,.2f} a {socio} guardado con fecha {fmt_fecha(fecha)}.", None, True


def guardar_lecturas(fecha, filas, precio):
    """filas: lista de {'vecino', 'anterior', 'actual'}. Cada vecino es una operación."""
    f = fecha.strftime("%Y-%m-%d")
    barra = st.progress(0.0) if len(filas) > 1 else None
    fallidas, total = [], 0.0
    for i, r in enumerate(filas):
        cons = r["actual"] - r["anterior"]
        tot = round(cons * precio, 2)
        concepto = f"Luz {cons}kw"
        lectura = {"socio": r["vecino"], "lectura_ant": r["anterior"], "lectura_act": r["actual"],
                   "consumo": cons, "precio_kwh": precio, "total": tot}
        _, err = registrar_sin_mostrar(operacion(f, "luz", concepto, tot, socio=r["vecino"]),
                                       [mov("Egreso", "Luz", r["vecino"], concepto, tot)], lectura)
        if err:
            fallidas.append(f"{r['vecino']}: {err}")
        else:
            total += tot
        if barra:
            barra.progress((i + 1) / len(filas))
    guardadas = len(filas) - len(fallidas)
    if fallidas:
        # las guardadas quedan en la planilla como "consumo 0" y no se repiten
        return None, (f"Se guardaron {guardadas} y fallaron {len(fallidas)}:\n\n- " + "\n- ".join(fallidas)), guardadas > 0
    st.session_state["planilla_version"] = st.session_state.get("planilla_version", 0) + 1
    for r in filas:
        for k in (f"luz_ant_{r['vecino']}", f"luz_act_{r['vecino']}"):
            st.session_state.pop(k, None)
    que = "1 lectura de luz guardada" if guardadas == 1 else f"{guardadas} lecturas de luz guardadas"
    return f"✅ {que} con fecha {fmt_fecha(fecha)} por ${total:,.2f}.", None, True


def guardar_credito(fecha, acreedores, monto, detalle, socios):
    movs = [mov("Egreso", "Gasto Interno", SOCIEDAD, f"Crédito Prorrateado: {detalle}", monto)]
    movs += [mov("Egreso", "Cuota Parte", v, f"Gasto: {detalle}", c) for v, c in prorratear(monto, socios)]
    movs += [mov("Ingreso", "Crédito Especial", a, f"Devolución: {detalle}", c) for a, c in prorratear(monto, acreedores)]
    _, err = registrar_sin_mostrar(operacion(fecha.strftime("%Y-%m-%d"), "credito", detalle, monto, prorratea=True), movs)
    if err:
        return None, err, False
    return f"✅ Crédito registrado con fecha {fmt_fecha(fecha)}.", None, True


def guardar_gasto_grupo(fecha, deudores, monto, detalle):
    movs = [mov("Egreso", "Gasto Real", SOCIEDAD, f"Adelanto: {detalle}", monto)]
    movs += [mov("Egreso", "Particular", d, f"Cobro: {detalle}", c) for d, c in prorratear(monto, deudores)]
    _, err = registrar_sin_mostrar(operacion(fecha.strftime("%Y-%m-%d"), "gasto_grupo", detalle, monto, caja=-1), movs)
    if err:
        return None, err, False
    return f"✅ Gasto de grupo registrado con fecha {fmt_fecha(fecha)}.", None, True


def descartar_pendiente():
    st.session_state.pop("pendiente", None)


def guardar_intereses(fecha, movs, total, concepto):
    op = operacion(fecha.strftime("%Y-%m-%d"), "interes", concepto, total)
    _, err = registrar_sin_mostrar(op, movs)
    if err:
        return None, err, False
    st.session_state.pop("calculo_intereses", None)
    return f"✅ Intereses de {len(movs)} vecinos guardados con fecha {fmt_fecha(fecha)} (${total:,.2f}).", None, True


@st.dialog("📅 Confirmar fecha", width="large", on_dismiss=descartar_pendiente)
def dialogo_confirmar():
    p = st.session_state.get("pendiente")
    if not p:
        st.rerun()
    st.markdown(p["resumen"])
    fecha = st.session_state.get("fecha_confirmacion", p["fecha"])
    st.markdown(f"#### ¿Seguro querés cargarlo con fecha **{fmt_fecha(fecha)}**?")

    def poner_fecha(d):
        st.session_state["fecha_confirmacion"] = d

    c1, c2, c3 = st.columns([2, 1, 1], vertical_alignment="bottom")
    c1.date_input("Cambiá la fecha si hace falta:", format="DD/MM/YYYY", key="fecha_confirmacion")
    ult = ultimo_dia_mes_anterior()
    c2.button(f"Último día {ult.strftime('%m/%Y')}", on_click=poner_fecha, args=(ult,), width="stretch")
    c3.button("Hoy", on_click=poner_fecha, args=(ahora().date(),), width="stretch")

    if fecha > ahora().date():
        st.warning("⚠️ Es una fecha futura.")
    if LIMITE and fecha < LIMITE.date():
        st.error(f"🔒 Los meses hasta {(LIMITE - pd.Timedelta(days=1)).strftime('%m/%Y')} están cerrados: "
                 "elegí otra fecha o reabrí el mes en Configuración.")
    if p.get("es_luz") and fecha != ult:
        st.info(f"💡 Las lecturas de luz se suelen asentar el último día del mes ({fmt_fecha(ult)}).")

    b1, b2 = st.columns([3, 1])
    if b1.button(f"✅ Sí, guardar con fecha {fmt_fecha(fecha)}", type="primary", width="stretch"):
        msg, err, algo = p["guardar"](fecha)
        if not err:
            st.session_state.pop("pendiente", None)
            flash(msg)
        st.error(err)
        if algo:
            # se guardó una parte: no se puede reintentar desde acá sin duplicar
            st.session_state.pop("pendiente", None)
            st.button("Cerrar", width="stretch")
            st.stop()
    if b2.button("Cancelar", width="stretch"):
        st.session_state.pop("pendiente", None)
        st.rerun()


def pedir_confirmacion(resumen, fecha, guardar, es_luz=False):
    """Deja la carga pendiente: el cartel de confirmación (con calendario) se abre
    al final de la página y sigue abierto hasta que se confirme o se cancele."""
    st.session_state["pendiente"] = {"resumen": resumen, "fecha": fecha, "guardar": guardar, "es_luz": es_luz}
    st.session_state["fecha_confirmacion"] = fecha


# --- MÓDULO 1: CARGA ---
if menu == "1. 📝 Cargar Op.":
    st.header("Cargar Gastos o Ingresos")

    tipo_op = st.radio("Tipo", ["Gasto (Salida)", "Ingreso (Cobro)"], horizontal=True)
    prorratea = False
    if tipo_op == "Ingreso (Cobro)":
        destino = "Cobro"
    else:
        modo = st.radio("Destino", ["General (Sociedad)", "Particular (Vecino)"], horizontal=True)
        destino = "Particular" if "Particular" in modo else "General"
        if destino == "General":
            prorratea = st.checkbox(
                f"Prorratear entre los {len(lista_nombres)} socios", value=True,
                help="Destildalo para gastos que no se dividen, como la factura de CPE "
                     "(la luz se recupera con los medidores de cada vecino).",
            )
            if not prorratea:
                st.caption("Se descuenta de la caja pero no se carga a los vecinos.")

    with st.form("form_carga", clear_on_submit=True):
        c1, c2 = st.columns(2)
        fecha_op = c1.date_input("Fecha", ahora(), format="DD/MM/YYYY")
        socio = None
        if destino != "General":
            socio = c2.selectbox("¿Quién paga?" if destino == "Cobro" else "Vecino", lista_nombres)

        c1, c2 = st.columns(2)
        monto = c1.number_input("Monto ($)", min_value=0.0, step=100.0)
        concepto = c2.text_input("Concepto")
        medio = None
        if destino == "Cobro":
            medio = MEDIOS_PAGO[st.radio("Medio de pago", list(MEDIOS_PAGO), horizontal=True)]
        enviado = st.form_submit_button("💾 GUARDAR")

    if enviado:
        concepto = concepto.strip()
        if monto <= 0:
            st.error("❌ El monto tiene que ser mayor a cero.")
        elif not concepto:
            st.error("❌ Poné un concepto.")
        elif destino == "General":
            detalle = f"prorrateado entre {len(lista_nombres)} socios" if prorratea else "sin prorratear"
            pedir_confirmacion(f"**Gasto general:** {concepto} — **${monto:,.2f}** ({detalle})", fecha_op,
                               partial(guardar_gasto_general, monto=monto, concepto=concepto,
                                       prorratea=prorratea, socios=list(lista_nombres)))
        elif destino == "Particular":
            pedir_confirmacion(f"**Cargo a {socio}:** {concepto} — **${monto:,.2f}**", fecha_op,
                               partial(guardar_cargo, socio=socio, monto=monto, concepto=concepto))
        else:
            medio_txt = next(k for k, v in MEDIOS_PAGO.items() if v == medio)
            pedir_confirmacion(f"**Cobro de {socio}:** {concepto} — **${monto:,.2f}** ({medio_txt})", fecha_op,
                               partial(guardar_cobro, socio=socio, monto=monto, concepto=concepto, medio=medio))

    mostrar_recibo_pendiente()

# --- MÓDULO 2: LUZ ---
elif menu == "2. ⚡ Luz":
    st.header("Carga de Luz")
    st.info(f"Precio del kWh actual: **${PRECIO_KWH}** (Configurado en Menú 8)")

    tab_planilla, tab_uno = st.tabs(["📋 Planilla del mes (todos)", "👤 Un vecino"])

    with tab_planilla:
        st.caption("Completá la columna **Actual** de los medidores que leíste; las filas vacías se ignoran. "
                   "Abajo ves el consumo y el importe de cada uno antes de guardar.")
        fecha_pl = st.date_input("Fecha de las lecturas", ultimo_dia_mes_anterior(), format="DD/MM/YYYY",
                                 key="fecha_planilla", help="Por defecto, el último día del mes anterior.")
        base = armar_base_planilla(lista_nombres, cargar_lecturas())
        version = st.session_state.get("planilla_version", 0)
        editado = st.data_editor(
            base, key=f"planilla_luz_{version}", hide_index=True, width="stretch",
            disabled=["Vecino", "Última lectura", "Promedio"],
            column_config={
                "Anterior": st.column_config.NumberColumn(min_value=0, step=1, format="%d",
                                                          help="Se trae sola. Sólo se edita la primera vez de un vecino."),
                "Actual": st.column_config.NumberColumn(min_value=0, step=1, format="%d",
                                                        help="Lo que marca hoy el medidor."),
                "Promedio": st.column_config.NumberColumn("Prom. kWh", format="%.0f",
                                                          help="Consumo promedio de las últimas 6 lecturas."),
            },
        )

        ev = evaluar_planilla_luz(editado, fecha_pl, PRECIO_KWH)
        cargadas = ev[ev["nivel"] != "vacio"]
        if cargadas.empty:
            st.caption("Todavía no completaste ninguna lectura.")
        else:
            ok = cargadas[cargadas["nivel"] == "ok"]
            avisos = cargadas[cargadas["nivel"] == "aviso"]
            errores = cargadas[cargadas["nivel"] == "error"]

            st.dataframe(
                cargadas[["Vecino", "Anterior", "Actual", "Consumo", "A pagar", "Estado"]],
                hide_index=True, width="stretch",
                column_config={"A pagar": st.column_config.NumberColumn(format="$%.2f"),
                               "Anterior": st.column_config.NumberColumn(format="%d"),
                               "Actual": st.column_config.NumberColumn(format="%d")},
            )
            if not errores.empty:
                st.error(f"❌ {len(errores)} filas con error no se van a guardar. Corregilas arriba.")
            incluir_avisos = False
            if not avisos.empty:
                incluir_avisos = st.checkbox(f"Revisé las {len(avisos)} filas con ⚠️ y quiero guardarlas igual")

            a_guardar = pd.concat([ok, avisos]) if incluir_avisos else ok
            total = a_guardar["A pagar"].sum() if not a_guardar.empty else 0
            if st.button(f"💾 Guardar {len(a_guardar)} lecturas (${total:,.2f})",
                         type="primary", disabled=a_guardar.empty):
                filas = [{"vecino": r["Vecino"], "anterior": int(r["Anterior"]), "actual": int(r["Actual"])}
                         for _, r in a_guardar.iterrows()]
                pedir_confirmacion(f"**{len(filas)} lecturas de luz** por **${total:,.2f}** en total",
                                   fecha_pl, partial(guardar_lecturas, filas=filas, precio=PRECIO_KWH), es_luz=True)

    with tab_uno:
        fecha_luz = st.date_input("Fecha de Registro", ultimo_dia_mes_anterior(), format="DD/MM/YYYY",
                                  key="fecha_luz_uno", help="Por defecto, el último día del mes anterior.")
        socio = st.selectbox("Vecino", lista_nombres)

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
                pedir_confirmacion(
                    f"**Luz de {socio}:** {ant} → {act} = {cons} kWh × ${pr:,.2f} = **${tot:,.2f}**", fecha_luz,
                    partial(guardar_lecturas, filas=[{"vecino": socio, "anterior": int(ant), "actual": int(act)}],
                            precio=pr), es_luz=True)

# --- MÓDULO 3: INTERESES ---
elif menu == "3. 📈 Cálculo Intereses":
    st.header("Actualización de Deuda e Intereses")

    col1, col2 = st.columns(2)
    col1.metric("Inflación Mensual", f"{INFLACION_MENSUAL}%")
    col2.metric("Punitorio Fijo", f"{PUNITORIO * 100:.1f}%")

    df = cargar_movimientos()
    ops = cargar_operaciones()
    hoy_dt = ahora()

    ya_aplicados = ops[
        (ops["tipo"] == "interes") & (~ops["anulada"])
        & (ops["Fecha"].dt.year == hoy_dt.year) & (ops["Fecha"].dt.month == hoy_dt.month)
    ]
    permitir_repetir = True
    if not ya_aplicados.empty:
        op_prev = ya_aplicados.iloc[-1]
        st.error(
            f"⛔ Ya se aplicaron intereses este mes (operación #{op_prev['id']} del "
            f"{op_prev['Fecha'].strftime('%d/%m/%Y')}, ${op_prev['monto_total']:,.2f}). "
            "Si estuvo mal, anulala desde el menú 9 y volvé a calcular."
        )
        permitir_repetir = st.checkbox("Entiendo, quiero aplicar intereses otra vez este mes")

    st.markdown("---")
    # Mes de expensas que se está cobrando (por defecto, el mes anterior al actual).
    # La deuda vencida es la que quedó del mes ANTERIOR a ese.
    meses = []
    d = datetime(hoy_dt.year, hoy_dt.month, 1)
    for _ in range(12):
        d = (d - pd.Timedelta(days=1)).replace(day=1)
        meses.append(d)
    mes_cobro = st.selectbox(
        "Mes de expensas que estás cobrando", meses, index=0,
        format_func=lambda x: f"{NOMBRES_MES[x.month - 1]} {x.year}",
    )
    corte = mes_cobro                                   # 1° del mes que se cobra
    ultimo_vencido = (corte - pd.Timedelta(days=1)).date()
    mes_vencido = f"{NOMBRES_MES[ultimo_vencido.month - 1]} {ultimo_vencido.year}"

    st.info(
        f"Se cobra interés sobre lo que cada vecino quedó debiendo de **{mes_vencido} y antes** "
        f"(cargos hasta el {fmt_fecha(ultimo_vencido)}, intereses anteriores incluidos), "
        f"descontando **todos los pagos hechos hasta hoy**. Los cargos de "
        f"{NOMBRES_MES[corte.month - 1].lower()} no generan interés todavía. "
        f"El recargo se carga con fecha de hoy ({fmt_fecha(hoy_dt.date())})."
    )
    etiqueta_ajuste = (f"Ajuste Mora deuda al {fmt_fecha(ultimo_vencido)} "
                       f"(Inflación {INFLACION_MENSUAL}% + Punitorio {PUNITORIO * 100:.0f}%)")

    calc = st.session_state.get("calculo_intereses")
    if calc and calc["corte"] != corte:
        calc = None   # cambiaron el mes: el cálculo anterior ya no vale

    if st.button("🔍 1. Calcular intereses"):
        filas = []
        for v in lista_nombres:
            m = df[df["Socio"] == v] if not df.empty else df
            if m.empty:
                continue
            pagos = m[m["Tipo"] == "Ingreso"]["Monto"].sum()
            cargos_vencidos = m[(m["Tipo"] == "Egreso") & (m["Fecha"] < pd.Timestamp(corte))]["Monto"].sum()
            saldo = pagos - cargos_vencidos
            if saldo < UMBRAL_DEUDA:
                deuda = abs(saldo)
                inf = deuda * (INFLACION_MENSUAL / 100)
                pun = (deuda + inf) * PUNITORIO
                filas.append({"Vecino": v, "Deuda vencida": round(deuda, 2), "Inflación": round(inf, 2),
                              "Punitorio": round(pun, 2), "Recargo": round(inf + pun, 2)})
        calc = {"corte": corte, "filas": filas}
        st.session_state["calculo_intereses"] = calc

    if calc is not None:
        if not calc["filas"]:
            st.success(f"👏 Ningún vecino tiene deuda vencida de {mes_vencido} o antes.")
        else:
            tabla = pd.DataFrame(calc["filas"])
            total = round(tabla["Recargo"].sum(), 2)
            st.subheader(f"Resultado: {len(tabla)} vecinos con deuda vencida")
            st.dataframe(tabla, hide_index=True, width="stretch",
                         column_config={c: st.column_config.NumberColumn(format="$%.2f")
                                        for c in ("Deuda vencida", "Inflación", "Punitorio", "Recargo")})
            st.warning(f"Se van a cargar intereses a {len(tabla)} vecinos por **${total:,.2f}** en total.")
            if st.button("🔥 2. Guardar intereses", type="primary", disabled=not permitir_repetir):
                movs = [mov("Egreso", "Financiero", f["Vecino"], etiqueta_ajuste, f["Recargo"]) for f in calc["filas"]]
                pedir_confirmacion(
                    f"**Intereses** a {len(movs)} vecinos por **${total:,.2f}** "
                    f"(deuda vencida al {fmt_fecha(ultimo_vencido)})",
                    hoy_dt.date(), partial(guardar_intereses, movs=movs, total=total, concepto=etiqueta_ajuste))

# --- MÓDULO 4: ESPECIALES ---
elif menu == "4. ⚖️ Movimientos Especiales":
    st.header("Operaciones Contables Avanzadas")
    tab1, tab2 = st.tabs(["Créditos (Socio presta)", "Gastos a Grupo (Sociedad paga)"])

    with tab1:
        st.subheader("Crédito a Socios")
        st.caption("Un socio pagó algo de la sociedad con su plata: se divide entre todos y se le acredita a él. No mueve la caja.")
        with st.form("form_credito", clear_on_submit=True):
            fecha_credito = st.date_input("Fecha del Crédito", ahora(), key="fc_cred", format="DD/MM/YYYY")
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
                pedir_confirmacion(
                    f"**Crédito:** {det_cred} — **${monto_cred:,.2f}**, prorrateado entre todos y acreditado a "
                    f"{', '.join(socios_acreedores)}", fecha_credito,
                    partial(guardar_credito, acreedores=list(socios_acreedores), monto=monto_cred,
                            detalle=det_cred, socios=list(lista_nombres)))

    with tab2:
        st.subheader("Gastos de Grupo")
        st.caption("La sociedad paga algo que corresponde sólo a algunos vecinos: sale de la caja y se les cobra a ellos.")
        with st.form("form_grupo", clear_on_submit=True):
            fecha_grupo = st.date_input("Fecha del Gasto", ahora(), key="fc_gasto", format="DD/MM/YYYY")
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
                pedir_confirmacion(
                    f"**Gasto de grupo:** {det_gasto} — **${monto_gasto:,.2f}**, cobrado a {', '.join(socios_deudores)}",
                    fecha_grupo, partial(guardar_gasto_grupo, deudores=list(socios_deudores),
                                         monto=monto_gasto, detalle=det_gasto))

# --- MÓDULO 5: CUENTAS ---
elif menu == "5. 🔍 Cuentas":
    st.subheader(f"Movimientos: {mes_selec}/{anio_selec}")
    df = cargar_movimientos()
    if not df.empty:
        vecino = st.selectbox("Vecino", lista_nombres)
        df_v = df[df["Socio"] == vecino]
        df_ant = df_v[df_v["Fecha"] < f_ini]
        sal_ant = df_ant[df_ant["Tipo"] == "Ingreso"]["Monto"].sum() - df_ant[df_ant["Tipo"] == "Egreso"]["Monto"].sum()
        df_mes = df_v[(df_v["Fecha"] >= f_ini) & (df_v["Fecha"] < f_fin)].sort_values("Fecha")
        ing = df_mes[df_mes["Tipo"] == "Ingreso"]["Monto"].sum()
        egr = df_mes[df_mes["Tipo"] == "Egreso"]["Monto"].sum()
        sal_fin = sal_ant + ing - egr
        c1, c2, c3 = st.columns(3)
        c1.metric("Saldo Anterior", f"${sal_ant:,.2f}")
        c2.metric("Movimientos Mes", f"${ing - egr:,.2f}")
        c3.metric("Saldo Cierre", f"${sal_fin:,.2f}", delta_color="normal" if sal_fin >= 0 else "inverse")
        st.dataframe(df_mes[["Fecha", "Concepto", "Tipo", "Monto", "operacion_id"]].rename(columns={"operacion_id": "Op."}),
                     width="stretch", hide_index=True)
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
        df_mes = df_v[(df_v["Fecha"] >= f_ini) & (df_v["Fecha"] < f_fin)].sort_values("Fecha")

        txt = f"*RESUMEN {mes_selec}/{anio_selec}*\nVecino: {vecino}\n"
        txt += f"Saldo Anterior: ${sal_ant:,.2f}\n----------------\n"

        sal_temp = sal_ant
        for _, r in df_mes.iterrows():
            sig = "+" if r["Tipo"] == "Ingreso" else "-"
            m = r["Monto"]
            sal_temp += m if r["Tipo"] == "Ingreso" else -m

            concepto = str(r["Concepto"]).strip()
            anulacion = concepto.startswith("ANULACIÓN")
            if anulacion:
                concepto = concepto.split(":", 1)[1].strip() if ":" in concepto else concepto
            if ":" in concepto:
                concepto = concepto.split(":", 1)[1].strip()
            concepto_corto = ("Anul. " if anulacion else "") + concepto[:18]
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

# --- MÓDULO 7: PDF Y CIERRE ---
elif menu == "7. 📄 PDF y Cierre":
    st.header(f"Informe Financiero: {mes_selec}/{anio_selec}")
    df = cargar_movimientos()
    ops = cargar_operaciones()

    sal_ini = ops[ops["Fecha"] < f_ini]["importe_caja"].sum()
    ops_mes = ops[(ops["Fecha"] >= f_ini) & (ops["Fecha"] < f_fin)]
    entradas = ops_mes[ops_mes["importe_caja"] > 0]["importe_caja"].sum()
    salidas = -ops_mes[ops_mes["importe_caja"] < 0]["importe_caja"].sum()
    c1, c2, c3, c4 = st.columns(4)
    c1.metric("Saldo inicial caja", f"${sal_ini:,.2f}")
    c2.metric("Entradas", f"${entradas:,.2f}")
    c3.metric("Salidas", f"${salidas:,.2f}")
    c4.metric("Saldo cierre caja", f"${sal_ini + entradas - salidas:,.2f}")

    if st.button("🖨️ Generar PDF"):
        pdf_data = generar_pdf_caja(ops_mes, df, sal_ini, mes_selec, anio_selec, lista_nombres, f_fin)
        st.download_button("📥 DESCARGAR PDF", pdf_data,
                           file_name=f"Informe_Villa_{mes_selec}_{anio_selec}.pdf",
                           mime="application/pdf", type="primary")

    st.write("---")
    st.subheader("🔒 Cierre del mes")
    if LIMITE and f_ini < LIMITE:
        st.success(f"{mes_selec}/{anio_selec} está cerrado. Para corregir algo, reabrilo en Configuración "
                   "o anulá con fecha de hoy (menú 9).")
    elif f_fin > ahora():
        st.info("El mes todavía no terminó.")
    else:
        st.caption("Al cerrar el mes no se puede cargar ni borrar nada con fecha de este mes o anteriores, "
                   "así el informe que mandaste no cambia. Las correcciones se hacen anulando con fecha de hoy.")
        confirmar = st.checkbox(f"Revisé el informe de {mes_selec}/{anio_selec} y quiero cerrarlo")
        if st.button(f"🔒 Cerrar {mes_selec}/{anio_selec}", disabled=not confirmar):
            cerrar_mes(f_ini)
            flash(f"✅ {mes_selec}/{anio_selec} cerrado.")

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

    st.write("---")
    st.subheader("🔒 Meses cerrados")
    cerrados = df_cierres[df_cierres["cerrado_en"].notna()]
    if cerrados.empty:
        st.caption("Todavía no se cerró ningún mes.")
    else:
        ultimo = cerrados["periodo"].max()
        st.write(", ".join(p.strftime("%m/%Y") for p in cerrados["periodo"]))
        st.caption("Sólo se puede reabrir el último mes cerrado.")
        if st.button(f"🔓 Reabrir {ultimo.strftime('%m/%Y')}"):
            reabrir_mes(ultimo)
            flash(f"✅ {ultimo.strftime('%m/%Y')} reabierto.")

# --- MÓDULO 9: CORREGIR / ANULAR ---
elif menu == "9. 🛠️ Corregir/Anular":
    st.header("Corregir o Anular una Operación")
    st.info(
        "Cada carga es una **operación**: un gasto general incluye las cuotas de todos los vecinos, "
        "un crédito incluye las devoluciones, etc. **'Anular'** genera la operación contraria con "
        "fecha de hoy y deja el original en el historial. **'Borrar definitivo'** es sólo para "
        "cargas de prueba o errores obvios que nadie vio todavía."
    )

    df = cargar_movimientos()
    ops = cargar_operaciones()
    if ops.empty:
        st.info("Todavía no hay operaciones cargadas.")
    else:
        filtro = st.selectbox("Filtrar por vecino", ["TODOS", "Sólo generales"] + lista_nombres)
        if filtro == "TODOS":
            ops_f = ops
        elif filtro == "Sólo generales":
            ops_f = ops[ops["socio"].isna()]
        else:
            ids_op = set(df[df["Socio"] == filtro]["operacion_id"].dropna().astype(int))
            ops_f = ops[ops["id"].isin(ids_op)]
        ops_f = ops_f.sort_values(["Fecha", "id"], ascending=False).head(50)

        if ops_f.empty:
            st.warning("No hay operaciones para ese filtro.")
        else:
            def etiqueta(o):
                marca = " [ANULADA]" if o["anulada"] else ""
                quien = o["socio"] if isinstance(o["socio"], str) and o["socio"] else "General"
                return (f"#{o['id']} | {o['Fecha'].strftime('%d/%m/%Y')} | {TIPOS_OP.get(o['tipo'], o['tipo'])} | "
                        f"{quien} | {o['concepto']} | ${o['monto_total']:,.2f}{marca}")

            opciones = {etiqueta(o): o for _, o in ops_f.iterrows()}
            op_sel = opciones[st.selectbox("Elegí la operación", list(opciones.keys()))]
            movs_op = df[df["operacion_id"] == op_sel["id"]]

            st.write("---")
            c1, c2, c3 = st.columns(3)
            c1.write(f"**Tipo:** {TIPOS_OP.get(op_sel['tipo'], op_sel['tipo'])}")
            c2.write(f"**Fecha:** {op_sel['Fecha'].strftime('%d/%m/%Y')}")
            c3.write(f"**Caja:** {'entra' if op_sel['caja'] > 0 else 'sale' if op_sel['caja'] < 0 else 'no afecta'}")
            st.dataframe(movs_op[["id", "Socio", "Categoria", "Concepto", "Tipo", "Monto"]],
                         width="stretch", hide_index=True)

            if op_sel["tipo"] == "cobro" and pd.notna(op_sel["recibo_nro"]):
                if st.button(f"🧾 Reimprimir recibo Nº {int(op_sel['recibo_nro']):06d}"):
                    preparar_recibo(op_sel)
                mostrar_recibo_pendiente()

            with st.expander("📅 Cambiar la fecha de esta operación"):
                st.caption("Mueve la operación con todos sus movimientos (y la lectura, si es luz) a otra fecha. "
                           "No se puede mover desde ni hacia un mes cerrado.")
                nueva = st.date_input("Nueva fecha", op_sel["Fecha"].date(), format="DD/MM/YYYY",
                                      key=f"nueva_fecha_{op_sel['id']}")
                if st.button("Cambiar fecha", key=f"btn_fecha_{op_sel['id']}"):
                    if nueva == op_sel["Fecha"].date():
                        st.info("Es la misma fecha que ya tiene.")
                    elif cambiar_fecha_operacion(op_sel["id"], nueva):
                        flash(f"✅ Operación #{op_sel['id']} movida al {fmt_fecha(nueva)}.")

            c1, c2 = st.columns(2)
            with c1:
                st.subheader("↩️ Anular (recomendado)")
                if op_sel["tipo"] == "anulacion":
                    st.info("Esta operación ya es una anulación. Si estuvo mal, borrala definitivamente.")
                elif op_sel["anulada"]:
                    st.info("Ya está anulada.")
                elif st.button(f"Anular operación #{op_sel['id']} ({len(movs_op)} mov.)"):
                    nuevo = anular_operacion(op_sel["id"])
                    if nuevo:
                        flash(f"✅ Operación #{op_sel['id']} anulada (anulación #{nuevo}).")

            with c2:
                st.subheader("🗑️ Borrado definitivo")
                confirmacion = st.text_input("Escribí BORRAR para confirmar", key="confirmar_borrado")
                if st.button(f"Borrar operación #{op_sel['id']}", type="secondary"):
                    if confirmacion.strip().upper() != "BORRAR":
                        st.error("❌ Tenés que escribir BORRAR para confirmar.")
                    elif eliminar_operacion(op_sel["id"]):
                        flash(f"✅ Operación #{op_sel['id']} borrada definitivamente.")


# --- Cartel de confirmación de fecha (si hay una carga pendiente) ---
if st.session_state.get("pendiente"):
    dialogo_confirmar()
