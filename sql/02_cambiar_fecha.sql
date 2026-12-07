-- ============================================================================
-- Villa Soñada · Migración 02: cambiar la fecha de una operación
-- Correr una vez en Supabase → SQL Editor (se puede repetir sin problema).
-- ============================================================================

-- Mueve una operación con todos sus movimientos (y su lectura de luz) a otra
-- fecha. No deja mover desde ni hacia un mes cerrado.
create or replace function cambiar_fecha_operacion(p_op bigint, p_fecha date)
returns void language plpgsql as $$
declare
  o operaciones%rowtype;
begin
  select * into o from operaciones where id = p_op for update;
  if not found then
    raise exception 'La operación #% no existe.', p_op;
  end if;
  perform verificar_mes_abierto(o.fecha);
  perform verificar_mes_abierto(p_fecha);

  update operaciones set fecha = p_fecha where id = p_op;
  update movimientos set fecha = p_fecha where operacion_id = p_op;
  update lecturas    set fecha = p_fecha where operacion_id = p_op;
end $$;

revoke execute on function cambiar_fecha_operacion(bigint, date) from public, anon, authenticated;
grant  execute on function cambiar_fecha_operacion(bigint, date) to service_role;

notify pgrst, 'reload schema';
