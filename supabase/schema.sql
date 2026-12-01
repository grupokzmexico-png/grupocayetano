-- Descarga SAT en la nube: esquema de Supabase.
-- Ejecútalo una vez en Supabase > SQL Editor. Se puede volver a ejecutar sin perder datos.

create table if not exists contribuyentes (
  rfc     text primary key,
  nombre  text not null default '',
  creado  timestamptz not null default now()
);

-- Sesión del portal del SAT (cookies cifradas con APP_SECRET). estado: captcha | activa
create table if not exists sesiones_sat (
  rfc            text primary key,
  estado         text not null,
  datos          text not null,
  actualizado    timestamptz not null default now(),
  bloqueo_hasta  timestamptz
);

create table if not exists solicitudes (
  id          text primary key,
  rfc         text not null references contribuyentes(rfc) on delete cascade,
  tipo        text not null,              -- emitidos | recibidos
  formato     text not null,              -- CFDI | Metadata
  desde       date not null,
  hasta       date not null,
  estado      text not null default 'pendiente',
  mensaje     text not null default '',
  num_cfdis   integer,
  archivos    integer not null default 0, -- XML nuevos descargados
  ya          integer not null default 0, -- ya estaban en el almacén
  sin_xml     integer not null default 0, -- sin XML disponible (cancelados)
  fallos      integer not null default 0, -- XML seguidos que el SAT no entregó
  fase        text not null default 'listar',  -- listar | bajar
  cursor      integer not null default 0,      -- siguiente día por consultar
  avisos      jsonb not null default '[]'::jsonb,
  creado      timestamptz not null default now(),
  creado_por  text not null default ''
);
create index if not exists solicitudes_estado on solicitudes (estado, creado);

-- Lo que el portal listó para cada solicitud (con estatus y liga del XML).
create table if not exists listado (
  solicitud_id  text not null references solicitudes(id) on delete cascade,
  uuid          text not null,
  rfc           text not null,
  datos         jsonb not null,
  url_xml       text not null default '',
  descargado    boolean not null default false,
  primary key (solicitud_id, uuid)
);
create index if not exists listado_pendientes on listado (solicitud_id) where not descargado;

-- Un renglón por XML guardado en Storage. "datos" es el CFDI leído completo (para el Excel),
-- "resumen" lo mínimo para la pantalla de Comprobantes.
create table if not exists cfdis (
  rfc      text not null,
  origen   text not null,                 -- Emitidos | Recibidos
  uuid     text not null,
  mes      text not null,                 -- AAAA-MM de emisión
  fecha    text not null,                 -- fecha de emisión del XML (texto ISO)
  tipo     text not null default '',      -- I E P N T
  ruta     text not null,                 -- ruta en el bucket cfdi
  resumen  jsonb,
  datos    jsonb,
  creado   timestamptz not null default now(),
  primary key (rfc, origen, uuid)
);
create index if not exists cfdis_rfc_fecha on cfdis (rfc, fecha);
create index if not exists cfdis_rfc_mes on cfdis (rfc, mes);

-- Vigente / Cancelado por UUID (el XML no lo trae).
create table if not exists estados (
  rfc     text not null,
  uuid    text not null,
  estado  text not null,
  primary key (rfc, uuid)
);

create table if not exists plantillas (
  nombre  text primary key,
  datos   jsonb not null,
  orden   bigserial
);

create table if not exists bitacora (
  id       bigserial primary key,
  ts       timestamptz not null default now(),
  usuario  text not null default '',
  mensaje  text not null
);

create or replace view almacen_resumen with (security_invoker = true) as
  select rfc, mes,
         count(*) filter (where origen = 'Emitidos')  as emitidos,
         count(*) filter (where origen = 'Recibidos') as recibidos
  from cfdis group by rfc, mes;

-- Seguridad: solo el servidor (llave service_role) puede leer o escribir.
-- RLS activo y sin políticas = nadie más entra, ni con la llave anon.
alter table contribuyentes enable row level security;
alter table sesiones_sat   enable row level security;
alter table solicitudes    enable row level security;
alter table listado        enable row level security;
alter table cfdis          enable row level security;
alter table estados        enable row level security;
alter table plantillas     enable row level security;
alter table bitacora       enable row level security;
revoke all on all tables in schema public from anon, authenticated;

-- Bucket privado para XML, listados, reportes y ZIP.
insert into storage.buckets (id, name, public)
values ('cfdi', 'cfdi', false)
on conflict (id) do nothing;
