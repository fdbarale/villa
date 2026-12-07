-- ============================================================================
-- Villa Soñada · Migración 01: operaciones, cierres de mes y recibos numerados
-- Correr UNA VEZ en Supabase → SQL Editor. No borra ni modifica datos:
-- sólo agrega tablas, columnas y funciones. La app vieja sigue funcionando.
-- ============================================================================

-- 1. Cabecera de cada carga (un gasto general = 1 operación con N movimientos)
create table if not exists operaciones (
  id           bigint generated always as identity primary key,
  fecha        date not null,
  tipo         text not null check (tipo in (
                 'gasto_general','gasto_particular','cobro','luz','interes',
                 'credito','gasto_grupo','anulacion','otro')),
  concepto     text not null,
  socio        text,                          -- null = operación general
  monto_total  numeric(14,2) not null,
  caja         smallint not null default 0 check (caja in (-1, 0, 1)),
                                              -- 1 entra plata, -1 sale, 0 no toca la caja
  prorratea    boolean not null default false,
  medio_pago   text check (medio_pago in ('efectivo','transferencia','otro')),
  recibo_nro   bigint unique,
  anula_a      bigint unique references operaciones(id),
  creado_en    timestamptz not null default now()
);
create index if not exists operaciones_fecha_idx on operaciones(fecha);

alter table movimientos add column if not exists operacion_id bigint references operaciones(id);
create index if not exists movimientos_operacion_idx on movimientos(operacion_id);

alter table lecturas add column if not exists operacion_id bigint references operaciones(id);

create sequence if not exists recibo_nro_seq;

-- 2. Cierres de mes: con un mes cerrado no se puede cargar ni borrar con fecha
--    de ese mes o anteriores (las anulaciones se hacen con fecha de hoy).
create table if not exists cierres (
  periodo     date primary key,               -- primer día del mes
  cerrado_en  timestamptz
);

alter table operaciones enable row level security;   -- la app usa service_role
alter table cierres     enable row level security;

-- 3. Funciones ---------------------------------------------------------------

create or replace function verificar_mes_abierto(p_fecha date)
returns void language plpgsql as $$
declare v_limite date;
begin
  select (max(periodo) + interval '1 month')::date into v_limite
  from cierres where cerrado_en is not null;
  if v_limite is not null and p_fecha < v_limite then
    raise exception 'Los meses hasta % están cerrados. Para cargar o borrar con fecha %, reabrí el mes en Configuración.',
      to_char(v_limite - 1, 'MM/YYYY'), to_char(p_fecha, 'DD/MM/YYYY');
  end if;
end $$;

-- Registra una operación con todos sus movimientos (y la lectura de luz si
-- corresponde) en una sola transacción: o entra todo o no entra nada.
create or replace function registrar_operacion(p_op jsonb, p_movs jsonb, p_lectura jsonb default null)
returns jsonb language plpgsql as $$
declare
  v_id     bigint;
  v_recibo bigint;
  v_fecha  date := (p_op->>'fecha')::date;
begin
  perform verificar_mes_abierto(v_fecha);

  if jsonb_array_length(coalesce(p_movs, '[]'::jsonb)) = 0 then
    raise exception 'La operación no tiene movimientos.';
  end if;

  if p_op->>'tipo' = 'cobro' and p_op->>'medio_pago' = 'efectivo' then
    v_recibo := nextval('recibo_nro_seq');
  end if;

  insert into operaciones (fecha, tipo, concepto, socio, monto_total, caja, prorratea, medio_pago, recibo_nro)
  values (v_fecha, p_op->>'tipo', p_op->>'concepto', p_op->>'socio',
          (p_op->>'monto_total')::numeric, coalesce((p_op->>'caja')::smallint, 0),
          coalesce((p_op->>'prorratea')::boolean, false), p_op->>'medio_pago', v_recibo)
  returning id into v_id;

  insert into movimientos (fecha, tipo, categoria, socio, concepto, monto, operacion_id)
  select v_fecha, m->>'tipo', m->>'categoria', m->>'socio', m->>'concepto', (m->>'monto')::numeric, v_id
  from jsonb_array_elements(p_movs) m;

  if p_lectura is not null then
    insert into lecturas (fecha, socio, lectura_ant, lectura_act, consumo, precio_kwh, total, operacion_id)
    values (v_fecha, p_lectura->>'socio',
            (p_lectura->>'lectura_ant')::numeric, (p_lectura->>'lectura_act')::numeric,
            (p_lectura->>'consumo')::numeric, (p_lectura->>'precio_kwh')::numeric,
            (p_lectura->>'total')::numeric, v_id);
  end if;

  return jsonb_build_object('id', v_id, 'recibo_nro', v_recibo);
end $$;

-- Anula una operación entera: crea la operación contraria con todos sus
-- movimientos invertidos. Si era luz, borra la lectura para que la próxima
-- "lectura anterior" sea la correcta.
create or replace function anular_operacion(p_op bigint, p_fecha date)
returns bigint language plpgsql as $$
declare
  o    operaciones%rowtype;
  v_id bigint;
begin
  select * into o from operaciones where id = p_op for update;
  if not found then
    raise exception 'La operación #% no existe.', p_op;
  end if;
  if o.tipo = 'anulacion' then
    raise exception 'La operación #% ya es una anulación. Si estuvo mal, borrala definitivamente.', p_op;
  end if;
  if exists (select 1 from operaciones where anula_a = p_op) then
    raise exception 'La operación #% ya está anulada.', p_op;
  end if;
  perform verificar_mes_abierto(p_fecha);

  insert into operaciones (fecha, tipo, concepto, socio, monto_total, caja, anula_a)
  values (p_fecha, 'anulacion', 'ANULACIÓN op #' || p_op || ': ' || o.concepto,
          o.socio, o.monto_total, -o.caja, p_op)
  returning id into v_id;

  insert into movimientos (fecha, tipo, categoria, socio, concepto, monto, operacion_id)
  select p_fecha,
         case when tipo = 'Ingreso' then 'Egreso' else 'Ingreso' end,
         categoria, socio, 'ANULACIÓN op #' || p_op || ': ' || concepto, monto, v_id
  from movimientos where operacion_id = p_op;

  delete from lecturas where operacion_id = p_op;
  return v_id;
end $$;

-- Borrado definitivo (sólo para errores de carga que nadie vio).
create or replace function eliminar_operacion(p_op bigint)
returns void language plpgsql as $$
declare
  o   operaciones%rowtype;
  v_a bigint;
begin
  select * into o from operaciones where id = p_op for update;
  if not found then
    raise exception 'La operación #% no existe.', p_op;
  end if;
  select id into v_a from operaciones where anula_a = p_op;
  if v_a is not null then
    raise exception 'La operación #% tiene una anulación (op #%). Borrá primero la anulación.', p_op, v_a;
  end if;
  perform verificar_mes_abierto(o.fecha);

  delete from movimientos where operacion_id = p_op;
  delete from lecturas    where operacion_id = p_op;
  delete from operaciones where id = p_op;
end $$;

-- Migración del historial: la app arma los grupos y los manda por lotes.
-- Sólo toca movimientos que todavía no tienen operación (se puede repetir).
create or replace function migrar_lote(p jsonb)
returns int language plpgsql as $$
declare
  item   jsonb;
  v_id   bigint;
  v_orig bigint;
  n      int := 0;
begin
  for item in select * from jsonb_array_elements(p) loop
    insert into operaciones (fecha, tipo, concepto, socio, monto_total, caja, prorratea, medio_pago)
    values ((item->'op'->>'fecha')::date, item->'op'->>'tipo', item->'op'->>'concepto',
            item->'op'->>'socio', (item->'op'->>'monto_total')::numeric,
            (item->'op'->>'caja')::smallint, coalesce((item->'op'->>'prorratea')::boolean, false),
            item->'op'->>'medio_pago')
    returning id into v_id;

    update movimientos set operacion_id = v_id
    where operacion_id is null
      and id in (select x::bigint from jsonb_array_elements_text(item->'mov_ids') x);

    if item->'op'->>'tipo' = 'luz' then
      update lecturas set operacion_id = v_id
      where operacion_id is null
        and socio = item->'op'->>'socio'
        and fecha::text = item->'op'->>'fecha';
    end if;

    -- anulación vieja que revirtió una operación completa: se enlazan
    if coalesce((item->>'cubre_todo')::boolean, false) and item ? 'anula_mov_id' then
      select operacion_id into v_orig from movimientos where id = (item->>'anula_mov_id')::bigint;
      if v_orig is not null and not exists (select 1 from operaciones where anula_a = v_orig) then
        update operaciones set anula_a = v_orig where id = v_id;
      end if;
    end if;

    n := n + 1;
  end loop;
  return n;
end $$;

-- Sólo la app (service_role) puede llamar a estas funciones
revoke execute on function verificar_mes_abierto(date)                from public, anon, authenticated;
revoke execute on function registrar_operacion(jsonb, jsonb, jsonb)    from public, anon, authenticated;
revoke execute on function anular_operacion(bigint, date)              from public, anon, authenticated;
revoke execute on function eliminar_operacion(bigint)                  from public, anon, authenticated;
revoke execute on function migrar_lote(jsonb)                          from public, anon, authenticated;
grant  execute on function verificar_mes_abierto(date)                to service_role;
grant  execute on function registrar_operacion(jsonb, jsonb, jsonb)    to service_role;
grant  execute on function anular_operacion(bigint, date)              to service_role;
grant  execute on function eliminar_operacion(bigint)                  to service_role;
grant  execute on function migrar_lote(jsonb)                          to service_role;

notify pgrst, 'reload schema';
