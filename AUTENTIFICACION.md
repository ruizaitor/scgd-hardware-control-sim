# Autenticación del Remote Portal (GELP)

Guía rápida de copia y pega para configurar credenciales de administrador en local (Windows) y en Google Cloud Run (`gelp-dev` / `lab-portal`).

- **Guest (`Enter as Guest`):** ve todos los datos reales, pero **Schedule Testing** está oculto y bloqueado (`403`), y no puede guardar ajustes compartidos de calibración.
- **Admin:** acceso completo + guardado compartido de ajustes de calibración (`POST /api/calibrations/adjustment`) + **Schedule Testing** + avisos de plasma puenteados solo a la sesión que lanzó la secuencia.
- **`PORTAL_ADMIN_PASSWORD_HASH`:** huella `scrypt:` irreversible de tu contraseña (tú siempre entras con tu contraseña normal).
- **`PORTAL_SECRET_KEY`:** clave interna de Flask para firmar las cookies de sesión.
- **Seguridad adicional:** protección CSRF (`X-CSRF-Token`) y límite de intentos de inicio de sesión por IP.

---

## 1. Configuración en local (Windows / PowerShell)

Abre PowerShell dentro de la carpeta `GELP_v0` y ejecuta los pasos en orden:

### Paso 1 — Crear usuario, hash y secret key (se guardan en tu usuario de Windows)
```powershell
$user = Read-Host "Usuario administrador"
$sec = Read-Host "Contraseña (no se verá al escribir)" -AsSecureString
$bstr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($sec)
$env:_TMP_PW = [Runtime.InteropServices.Marshal]::PtrToStringAuto($bstr)
[Runtime.InteropServices.Marshal]::ZeroFreeBSTR($bstr)

$lines = .venv\Scripts\python.exe -c "import os, secrets; from werkzeug.security import generate_password_hash; print(secrets.token_hex(32)); print(generate_password_hash(os.environ['_TMP_PW']))"
Remove-Item Env:_TMP_PW

[Environment]::SetEnvironmentVariable("PORTAL_SECRET_KEY", $lines[0], "User")
[Environment]::SetEnvironmentVariable("PORTAL_ADMIN_USER", $user.Trim(), "User")
[Environment]::SetEnvironmentVariable("PORTAL_ADMIN_PASSWORD_HASH", $lines[1], "User")
Write-Host "OK: Credenciales guardadas." -ForegroundColor Green
```

### Paso 2 — Comprobar que quedaron guardadas (sin mostrar secretos)
```powershell
foreach ($n in 'PORTAL_ADMIN_USER','PORTAL_ADMIN_PASSWORD_HASH','PORTAL_SECRET_KEY') {
  Set-Item "Env:$n" ([Environment]::GetEnvironmentVariable($n, 'User'))
}
Write-Host "Usuario: $env:PORTAL_ADMIN_USER"
Write-Host "Hash configurado: $($env:PORTAL_ADMIN_PASSWORD_HASH.StartsWith('scrypt:'))"
Write-Host "Secret key longitud: $($env:PORTAL_SECRET_KEY.Length) caracteres"
```

### Paso 3 — Lanzar el portal en local
En Git Bash:
```bash
./lanzar_portal.sh
```
Abrir en el navegador: `http://127.0.0.1:8080`

---

## 2. Subir las credenciales a Google Cloud Run (`gelp-dev` / `lab-portal`)

*(Ejecutar una sola vez con una cuenta con permisos `Owner` o `Secret Manager Admin` en `gelp-dev`.)*

### Paso 1 — Crear los secretos en Secret Manager desde tus variables de Windows
```powershell
.venv\Scripts\python.exe -c "
import shutil, subprocess, winreg
gcloud = shutil.which('gcloud')
project = 'gelp-dev'
mapping = [
    ('PORTAL_SECRET_KEY', 'portal-secret-key'),
    ('PORTAL_ADMIN_USER', 'portal-admin-user'),
    ('PORTAL_ADMIN_PASSWORD_HASH', 'portal-admin-password-hash'),
]
with winreg.OpenKey(winreg.HKEY_CURRENT_USER, 'Environment') as key:
    for env_name, secret_name in mapping:
        val = winreg.QueryValueEx(key, env_name)[0].strip()
        if subprocess.run([gcloud, 'secrets', 'describe', secret_name, f'--project={project}'], capture_output=True).returncode != 0:
            subprocess.run([gcloud, 'secrets', 'create', secret_name, '--replication-policy=automatic', f'--project={project}'], check=True)
        subprocess.run([gcloud, 'secrets', 'versions', 'add', secret_name, '--data-file=-', f'--project={project}'], input=val.encode('utf-8'), check=True)
        print('OK:', secret_name)
"
```

### Paso 2 — Dar permiso de lectura a la cuenta de servicio de Cloud Run
En Bash / Cloud Shell:
```bash
for s in portal-secret-key portal-admin-user portal-admin-password-hash; do
  gcloud secrets add-iam-policy-binding "$s" \
    --project=gelp-dev \
    --member="serviceAccount:474692018619-compute@developer.gserviceaccount.com" \
    --role="roles/secretmanager.secretAccessor"
done
```
O en PowerShell:
```powershell
foreach ($s in 'portal-secret-key','portal-admin-user','portal-admin-password-hash') {
  gcloud secrets add-iam-policy-binding $s `
    --project=gelp-dev `
    --member="serviceAccount:474692018619-compute@developer.gserviceaccount.com" `
    --role="roles/secretmanager.secretAccessor"
}
```

### Paso 3 — Enlazar los secretos al servicio Cloud Run `lab-portal`
```bash
gcloud run services update lab-portal \
  --project=gelp-dev \
  --region=europe-west1 \
  --update-secrets="PORTAL_SECRET_KEY=portal-secret-key:latest,PORTAL_ADMIN_USER=portal-admin-user:latest,PORTAL_ADMIN_PASSWORD_HASH=portal-admin-password-hash:latest"
```

---

## 3. Añadir varios administradores en Cloud Run (sin compartir contraseñas)

### Paso 1 — Cada compañero genera SOLO su hash en PowerShell y comparte únicamente `usuario` + `scrypt:...`
```powershell
$sec = Read-Host "Tu contraseña" -AsSecureString
$bstr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($sec)
$env:_TMP_PW = [Runtime.InteropServices.Marshal]::PtrToStringAuto($bstr)
[Runtime.InteropServices.Marshal]::ZeroFreeBSTR($bstr)
.venv\Scripts\python.exe -c "import os; from werkzeug.security import generate_password_hash; print(generate_password_hash(os.environ['_TMP_PW']))"
Remove-Item Env:_TMP_PW
```

### Paso 2 — Crear el secreto JSON con todos los administradores (sustituir usuarios y hashes)
```bash
cat <<'EOF' | gcloud secrets create portal-auth-users-json --replication-policy=automatic --project=gelp-dev --data-file=-
{
  "aitor": "scrypt:32768:8:1$HASH_AITOR",
  "cristian": "scrypt:32768:8:1$HASH_CRISTIAN",
  "andres": "scrypt:32768:8:1$HASH_ANDRES"
}
EOF
```
*(Si el secreto ya existe y solo quieres actualizar la lista, cambia `create ... --replication-policy=automatic` por `versions add portal-auth-users-json`.)*

### Paso 3 — Dar permiso y enlazar a Cloud Run `lab-portal`
```bash
gcloud secrets add-iam-policy-binding portal-auth-users-json \
  --project=gelp-dev \
  --member="serviceAccount:474692018619-compute@developer.gserviceaccount.com" \
  --role="roles/secretmanager.secretAccessor"
```
```bash
gcloud run services update lab-portal \
  --project=gelp-dev \
  --region=europe-west1 \
  --update-secrets="PORTAL_AUTH_USERS_JSON=portal-auth-users-json:latest"
```
