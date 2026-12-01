"""Migración del historial a la tabla 'operaciones'.

Agrupa los movimientos viejos (que no tienen operacion_id) en las operaciones
que los generaron: un gasto general con sus cuotas, un crédito con sus
devoluciones, los intereses de un día, cada cobro, etc. Se usa una sola vez,
desde la app (Configuración aparece sola mientras haya movimientos sin migrar).
"""
import re
import pandas as pd
import streamlit as st

SOCIEDAD = "SOCIEDAD_GASTOS"


def id_anulado_por(concepto):
    """Formato viejo de anulación: 'ANULACIÓN de mov. #123: ...'."""
    m = re.match(r"ANULACIÓN de mov\. #(\d+):", str(concepto))
    return int(m.group(1)) if m else None


# Operaciones que generaban varias filas: (categoría, prefijo del concepto)
FAMILIAS_OPERACION = {
    "general": [("Gasto Real", ""), ("Cuota Parte", "Parte de: ")],
    "credito": [("Gasto Interno", "Crédito Prorrateado: "), ("Cuota Parte", "Gasto: "),
                ("Crédito Especial", "Devolución: ")],
    "grupo": [("Gasto Real", "Adelanto: "), ("Particular", "Cobro: ")],
}


def filas_de_la_operacion(df, fila):
    """Filas que se cargaron junto con 'fila' (misma fecha, categorías y
    conceptos de la misma familia). Si no hay nada seguro, sólo la fila."""
    sola = df[df["id"] == fila["id"]]
    concepto = str(fila["Concepto"])
    misma_fecha = df[df["Fecha"] == fila["Fecha"]]

    for partes in FAMILIAS_OPERACION.values():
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


def efecto_en_caja(df, df_completo):
    """Criterio de caja de la versión anterior (corregido): cuánto mueve la
    caja cada fila. Se usa para calcular el campo 'caja' de lo migrado."""
    if df.empty:
        return pd.Series(dtype=float)
    por_id = df_completo.drop_duplicates("id").set_index("id")

    def efecto(row):
        m = row["Monto"]
        if row["Socio"] == SOCIEDAD:
            if row["Categoria"] == "Gasto Real":
                return -m if row["Tipo"] == "Egreso" else m
            return 0.0
        if row["Categoria"] == "Crédito Especial":
            return 0.0
        id_orig = id_anulado_por(row["Concepto"])
        if row["Tipo"] == "Ingreso":
            return 0.0 if id_orig is not None else m
        if id_orig is not None and id_orig in por_id.index:
            orig = por_id.loc[id_orig]
            if orig["Tipo"] == "Ingreso" and orig["Categoria"] != "Crédito Especial":
                return -m
        return 0.0

    return df.apply(efecto, axis=1).astype(float)


def _inferir_tipo(rows, clase):
    if clase == "anulacion":
        return "anulacion", False, None
    if clase == "interes":
        return "interes", False, None
    soc = rows[rows["Socio"] == SOCIEDAD]
    if (soc["Categoria"] == "Gasto Interno").any() and soc["Concepto"].str.startswith("Crédito Prorrateado: ").any():
        return "credito", False, None
    if (soc["Categoria"] == "Gasto Real").any():
        if soc["Concepto"].str.startswith("Adelanto: ").any():
            return "gasto_grupo", False, None
        return "gasto_general", len(rows) > 1, None
    if len(rows) == 1:
        r = rows.iloc[0]
        if r["Categoria"] == "Luz":
            return "luz", False, None
        if r["Tipo"] == "Ingreso" and r["Categoria"] != "Crédito Especial":
            medio = "efectivo" if "efectivo" in str(r["Concepto"]).lower() else None
            return "cobro", False, medio
        if r["Tipo"] == "Egreso" and r["Socio"] != SOCIEDAD:
            return "gasto_particular", False, None
    return "otro", False, None


def _construir_op(rows, df_full, clase):
    efecto = round(float(efecto_en_caja(rows, df_full).sum()), 2)
    soc = rows[rows["Socio"] == SOCIEDAD]
    if abs(efecto) >= 0.01:
        caja, monto = (1 if efecto > 0 else -1), abs(efecto)
    else:
        caja = 0
        if len(soc):
            monto = float(soc["Monto"].iloc[0])
        elif len(rows) == 1:
            monto = float(rows["Monto"].iloc[0])
        else:
            monto = float(rows["Monto"].sum())
    socios = set(rows["Socio"]) - {SOCIEDAD}
    socio = next(iter(socios)) if (len(socios) == 1 and soc.empty) else None
    concepto = str(soc["Concepto"].iloc[0] if len(soc) else rows["Concepto"].iloc[0]) or "(sin concepto)"
    tipo, prorratea, medio = _inferir_tipo(rows, clase)
    return {
        "fecha": rows["Fecha"].iloc[0].strftime("%Y-%m-%d"),
        "tipo": tipo, "concepto": concepto, "socio": socio,
        "monto_total": round(monto, 2), "caja": int(caja),
        "prorratea": bool(prorratea), "medio_pago": medio,
    }


def planificar_migracion(df_pend, df_full):
    """Arma la lista de operaciones a crear. Cada item:
    {'op': {...}, 'mov_ids': [...], 'cubre_todo': bool, 'anula_mov_id': int (opcional)}"""
    es_rev = df_pend["Concepto"].map(lambda c: id_anulado_por(c) is not None)
    normales, reversos = df_pend[~es_rev], df_pend[es_rev]

    grupos = []        # (clase, [ids])
    grupo_de = {}      # id movimiento -> índice de grupo
    for _, df_dia in normales.groupby("Fecha"):
        asignados = set()
        intereses = df_dia[df_dia["Categoria"] == "Financiero"]["id"].tolist()
        if intereses:
            grupos.append(("interes", intereses))
            asignados |= set(intereses)
        for _, fila in df_dia.iterrows():
            if fila["id"] in asignados:
                continue
            ids = [i for i in filas_de_la_operacion(df_dia, fila)["id"] if i not in asignados]
            grupos.append(("normal", ids))
            asignados |= set(ids)
    for idx, (_, ids) in enumerate(grupos):
        for i in ids:
            grupo_de[i] = idx

    # Anulaciones viejas: se juntan las del mismo día que revierten la misma operación
    anul = {}
    for _, r in reversos.iterrows():
        orig = id_anulado_por(r["Concepto"])
        clave = (r["Fecha"], ("g", grupo_de[orig]) if orig in grupo_de else ("m", orig))
        anul.setdefault(clave, []).append((int(r["id"]), orig))

    por_id = df_pend.set_index("id")
    plan = []
    for clase, ids in grupos:
        rows = por_id.loc[ids].reset_index()
        plan.append({"op": _construir_op(rows, df_full, clase), "mov_ids": [int(i) for i in ids],
                     "cubre_todo": False})
    for (fecha, (k, ref)), pares in anul.items():
        ids = [p[0] for p in pares]
        originales = {p[1] for p in pares}
        cubre = k == "g" and originales == set(grupos[ref][1])
        rows = por_id.loc[ids].reset_index()
        plan.append({"op": _construir_op(rows, df_full, "anulacion"), "mov_ids": ids,
                     "cubre_todo": bool(cubre), "anula_mov_id": int(pares[0][1])})

    plan.sort(key=lambda it: min(it["mov_ids"]))   # los originales antes que sus anulaciones
    return plan


def panel_migracion(client, df_pend, df_full):
    st.header("🔄 Migración del historial a operaciones")
    st.write(
        f"Hay **{len(df_pend)} movimientos** cargados con la versión anterior que todavía no "
        "están agrupados en operaciones. Hasta migrarlos, el resto del sistema queda en pausa "
        "(los saldos de caja dependen de esto)."
    )
    plan = planificar_migracion(df_pend, df_full)

    resumen = pd.DataFrame([it["op"] for it in plan])
    st.subheader(f"Se van a crear {len(plan)} operaciones")
    st.dataframe(resumen["tipo"].value_counts().rename("cantidad"), use_container_width=False)

    caja_vieja = float(efecto_en_caja(df_pend, df_full).sum())
    caja_nueva = float((resumen["caja"] * resumen["monto_total"]).sum())
    c1, c2 = st.columns(2)
    c1.metric("Saldo de caja (cálculo anterior)", f"${caja_vieja:,.2f}")
    c2.metric("Saldo de caja (con operaciones)", f"${caja_nueva:,.2f}")
    if abs(caja_vieja - caja_nueva) > 0.05:
        st.error("❌ Los saldos no coinciden. No migres y avisá para revisarlo.")
        return

    parciales = [it for it in plan if it["op"]["tipo"] == "anulacion" and not it["cubre_todo"]]
    if parciales:
        st.warning(
            f"⚠️ Hay {len(parciales)} anulaciones viejas que revirtieron sólo una parte de una carga "
            "(por ejemplo el gasto de la sociedad pero no las cuotas de los vecinos). Se migran tal "
            "cual. Después de migrar, **no anules la operación original** sin revisarla: se "
            "revertiría dos veces la parte que ya estaba anulada."
        )
        st.dataframe(pd.DataFrame([it["op"] for it in parciales])[["fecha", "concepto", "monto_total"]],
                     hide_index=True)

    with st.expander("Ver detalle de las operaciones"):
        st.dataframe(resumen, use_container_width=True, hide_index=True)

    if st.button("🚀 Migrar historial", type="primary"):
        barra = st.progress(0.0)
        paso = 200
        for i in range(0, len(plan), paso):
            client.rpc("migrar_lote", {"p": plan[i:i + paso]}).execute()
            barra.progress(min(1.0, (i + paso) / len(plan)))
        st.cache_data.clear()
        st.session_state.pop("base_lista", None)
        st.session_state["flash"] = f"✅ Historial migrado: {len(plan)} operaciones creadas."
        st.rerun()
