# Descarga SAT en línea (Vercel + Supabase)

La versión en línea permite que todo el despacho use la app desde el navegador,
con usuario y contraseña, sin instalar nada. Comparte los mismos reportes y
plantillas que la app de escritorio.

| | App de escritorio (`Iniciar.bat`) | Versión en línea (Vercel) |
|---|---|---|
| Acceso al SAT | e.firma **y** RFC + contraseña | Solo RFC + contraseña (CIEC) con captcha |
| Dónde quedan los XML | Carpeta `Descargas\` de la PC | Supabase Storage (bucket privado `cfdi`) |
| Quién la usa | Quien esté en esa PC | Usuarios del despacho con su correo |
| Descarga en curso | Sigue mientras la ventana negra esté abierta | Sigue mientras la página esté abierta |

Las e.firmas **no** se suben a la nube: para descargas con e.firma sigue usando la app de escritorio.

## 1. Supabase (una sola vez)

1. Crea un proyecto en <https://supabase.com> (el plan gratuito alcanza para empezar: 500 MB de base de datos y 1 GB de archivos).
2. **SQL Editor** → pega el contenido de [`supabase/schema.sql`](supabase/schema.sql) → **Run**. Esto crea las tablas, el bucket privado `cfdi` y bloquea el acceso público.
3. **Authentication → Sign In / Providers → Email**: deja activo *Email*, y **desactiva "Allow new users to sign up"** para que nadie se registre por su cuenta.
4. **Authentication → Users → Add user → Create new user**: crea un usuario por persona del despacho (correo y contraseña; marca *Auto Confirm User*).
   Opcional: en *User Metadata* pon `{"nombre": "Ulises"}` para el saludo.
5. **Project Settings → API**: copia `Project URL`, la llave `anon` y la llave `service_role`.

## 2. Vercel

1. En <https://vercel.com> → **Add New → Project** → importa el repositorio `grupocayetano`.
   No cambies *Framework Preset* ni los comandos de build; `vercel.json` ya lo configura.
2. Antes de **Deploy**, en **Environment Variables** agrega:

   | Variable | Valor |
   |---|---|
   | `SUPABASE_URL` | Project URL de Supabase |
   | `SUPABASE_ANON_KEY` | llave `anon` |
   | `SUPABASE_SERVICE_ROLE_KEY` | llave `service_role` (secreta: solo vive en Vercel) |
   | `APP_SECRET` | texto al azar de 32+ caracteres: `python -c "import secrets; print(secrets.token_urlsafe(48))"` |

3. **Deploy**. Al terminar, abre `https://TU-PROYECTO.vercel.app/api/salud`: debe decir `"ok": true`.
4. Abre la app, entra con un usuario creado en el paso 1.4 y prueba **Mis clientes → Entrar al SAT** con un RFC.

Cada `git push` a `main` vuelve a publicar la app.

## 3. Pasar lo que ya tienes en la PC (opcional)

Sube contribuyentes, plantillas, estatus y todos los XML de `Descargas\`:

1. Copia `.env.example` como `.env` en la carpeta de la app y llena `SUPABASE_URL` y `SUPABASE_SERVICE_ROLE_KEY`.
2. Ejecuta: `.venv\Scripts\python.exe scripts\migrar_a_supabase.py`

Se puede repetir: lo que ya está en Supabase no se vuelve a subir. El archivo `.env` no se sube a GitHub (está en `.gitignore`).

## Cómo funciona por dentro

- `api/index.py`: app Flask; Vercel la ejecuta como función de Python. Valida la sesión con Supabase Auth (cookie `HttpOnly`) en cada petición.
- `nube/servicio.py`: la misma lógica que `app.py`, pero guardando en Supabase.
- **Cola por tramos**: Vercel no permite procesos de fondo, así que la página llama `/api/procesar` en bucle; cada llamada trabaja ~50 s y guarda el avance (día consultado y XML bajados). Si se cierra la pestaña o el SAT cierra la sesión, la solicitud sigue después donde se quedó.
- **Sesión del SAT**: las cookies del portal se guardan cifradas (`APP_SECRET`) en la tabla `sesiones_sat`. La contraseña del SAT nunca se guarda.
- `certs/sat_intermedios.pem`: certificado intermedio público de GlobalSign que el portal del SAT no envía; sin él la conexión TLS falla fuera de Windows. Vence en 2028; si el SAT cambia de certificado antes, hay que actualizarlo.
- `cfdi_lib.py`: lectura de CFDI, plantillas y Excel, compartida con la app de escritorio.

## Límites y riesgos a vigilar

- **Primera prueba real**: la conexión TLS, el captcha y guardar/restaurar la sesión del SAT se probaron desde la PC del despacho, pero no desde los servidores de Vercel (EE. UU.). Si el SAT bloquea esas IP o liga la sesión a la IP, el inicio de sesión fallará: revisa la **Bitácora** en la primera prueba.
- **Tiempo por llamada**: `vercel.json` pide 180 s. En el plan Hobby el máximo es 300 s (con Fluid Compute, activo por defecto en proyectos nuevos).
- **Espacio**: cada CFDI ocupa ~8 KB en Storage y ~3 KB en la base. El plan gratuito de Supabase (1 GB de archivos, 500 MB de base) alcanza para unos 100,000 comprobantes.
- **Límite del SAT**: 2,000 XML al día por RFC con contraseña, igual que en escritorio.
- Los ZIP por mes se arman en una sola llamada: para meses con muchos miles de XML pueden tardar o fallar; en ese caso usa los reportes Excel o la app de escritorio.
