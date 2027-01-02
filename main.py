from flask import Flask, request, render_template, redirect, session, url_for, send_file, jsonify, abort
from supabase import create_client
from flask_limiter import Limiter
from werkzeug.security import check_password_hash, generate_password_hash
import os
import re
import json
import urllib.request
import time
import secrets
import threading
import cloudinary
import cloudinary.uploader
from cryptography.fernet import Fernet
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from io import BytesIO
from reportlab.lib.pagesizes import letter
from reportlab.lib import colors
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer
from reportlab.lib.units import inch
import config
from traducciones import DICCIONARIO
from paises import PAISES_TIMEZONE
from planes import (PLANES, ORDEN_PLANES, FUNCIONES, ESTADOS_PLAN, ESTADO_TEXTOS,
                    DIAS_PRUEBA, calcular_plan_info, limite_alcanzado,
                    mensaje_bloqueo, PRECIOS_USD, ASESOR_EXTRA_USD, INSTALACION_USD,
                    MESES_GRATIS_ANUAL, OFERTA_CLAVE, calcular_precio_cliente,
                    region_precio, normalizar_oferta)
from reporte_semanal import generar_resumen_semanal
from email_service import (enviar_email_cliente, notificar_vendedor_lead_nuevo,
                           notificar_vendedor_cliente_marcado, enviar_seguimiento_automatico,
                           enviar_email_reset_password, enviar_reporte_semanal,
                           enviar_recordatorio_visita, enviar_confirmacion_visita_prospecto,
                           enviar_recordatorio_visita_prospecto)
from stats import obtener_stats
# ✅ Notificaciones push — pywebpush envía al navegador vía el estándar Web Push.
from pywebpush import webpush, WebPushException
# ✅ Contenido legal multi-idioma / multi-región (privacidad y términos)
from legal_content import IDIOMAS, REGIONES, LANG_TO_REGION_DEFAULT

app = Flask(__name__)
# ✅ Render pasa el tráfico por un proxy: sin esto todas las visitas parecen venir
# de 127.0.0.1 (el límite de intentos sería uno solo para todo el mundo).
from werkzeug.middleware.proxy_fix import ProxyFix
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1)

def get_remote_address():
    """
    ✅ IP real del visitante en Render. El tráfico pasa por Cloudflare y por los
    balanceadores internos de Render (IPs 10.x.x.x), así que request.remote_addr
    NO sirve. Se usa la cabecera que pone Cloudflare (no se puede falsificar desde
    afuera) y, si no existe, la última IP pública de X-Forwarded-For.
    La usan el límite de intentos, los logs y el registro de consentimiento.
    """
    import ipaddress
    for cabecera in ('CF-Connecting-IP', 'True-Client-IP'):
        valor = (request.headers.get(cabecera) or '').strip()
        if valor:
            return valor
    partes = [p.strip() for p in request.headers.get('X-Forwarded-For', '').split(',') if p.strip()]
    for p in reversed(partes):
        try:
            if ipaddress.ip_address(p).is_global:
                return p
        except ValueError:
            continue
    return request.remote_addr or '0.0.0.0'
app.secret_key = config.SECRET_KEY

# ✅ Filtro para parsear JSON dentro de templates (usado en portal_prospecto.html
# para leer imagen_url, que se guarda como texto JSON en la tabla propiedades)
app.jinja_env.filters['fromjson'] = json.loads

# ============================================================
# ✅ CIFRADO — protege la contraseña de aplicación de Gmail
# ============================================================
_encryption_key = os.environ.get("ENCRYPTION_KEY", "")
_fernet = Fernet(_encryption_key.encode()) if _encryption_key else None

def cifrar_texto(texto_plano):
    if not texto_plano or not _fernet:
        return None
    return _fernet.encrypt(texto_plano.encode()).decode()

def descifrar_texto(texto_cifrado):
    if not texto_cifrado or not _fernet:
        return None
    try:
        return _fernet.decrypt(texto_cifrado.encode()).decode()
    except Exception:
        return None

# ============================================================
# ✅ NOTIFICACIONES PUSH (Web Push / VAPID)
# ============================================================
VAPID_PUBLIC_KEY = os.environ.get("VAPID_PUBLIC_KEY", "")
VAPID_PRIVATE_KEY = os.environ.get("VAPID_PRIVATE_KEY", "")
VAPID_CLAIM_EMAIL = os.environ.get("VAPID_CLAIM_EMAIL", "")
_PUSH_CONFIGURADO = bool(VAPID_PUBLIC_KEY and VAPID_PRIVATE_KEY and VAPID_CLAIM_EMAIL)

def enviar_push_notification(cliente_id, asesor_id, titulo, cuerpo, url_destino="/"):
    """
    Manda una notificación push a todas las suscripciones que apliquen:
    - Si asesor_id es None → se manda al dueño Y a cualquier asesor suscrito
      (caso: lead nuevo sin asignar, cualquiera puede tomarlo).
    - Si asesor_id tiene valor → se manda solo a las suscripciones de ESE
      asesor y al dueño (el dueño siempre ve todo).
    Corre en un hilo aparte para no bloquear la respuesta al usuario, igual
    que ya se hace con los correos de confirmación de visita.
    """
    if not _PUSH_CONFIGURADO:
        return  # notificaciones push no configuradas en este entorno — no hacer nada
    # ✅ Plan: solo si incluye notificaciones push y la cuenta no está en solo lectura
    try:
        info_plan = get_plan_info(cliente_id)
        if 'push' not in info_plan['funciones'] or info_plan['solo_lectura']:
            return
    except Exception:
        pass

    def _enviar():
        try:
            query = supabase.table("push_subscriptions").select("*").eq("cliente_id", cliente_id)
            resultado = query.execute()
            subs = resultado.data or []
            payload = json.dumps({"title": titulo, "body": cuerpo, "url": url_destino})
            for sub in subs:
                # El dueño está suscrito con asesor_id=None y siempre recibe.
                # Un asesor solo recibe si el lead es suyo o no está asignado.
                sub_asesor_id = sub.get("asesor_id")
                if sub_asesor_id is not None and asesor_id is not None and sub_asesor_id != asesor_id:
                    continue
                try:
                    webpush(
                        subscription_info={
                            "endpoint": sub["endpoint"],
                            "keys": {"p256dh": sub["p256dh"], "auth": sub["auth"]}
                        },
                        data=payload,
                        vapid_private_key=VAPID_PRIVATE_KEY,
                        vapid_claims={"sub": VAPID_CLAIM_EMAIL}
                    )
                except WebPushException as e:
                    # 404/410 = la suscripción ya no existe (usuario desinstaló,
                    # borró permisos, etc.) — la limpiamos de la base de datos.
                    status = getattr(e.response, "status_code", None)
                    if status in (404, 410):
                        supabase.table("push_subscriptions").delete().eq("id", sub["id"]).execute()
                    else:
                        print(f"⚠️ Error push (endpoint {sub['endpoint'][:40]}...): {e}")
        except Exception as e:
            print(f"⚠️ Error general enviando push: {e}")

    threading.Thread(target=_enviar, daemon=True).start()

# ============================================================
# ✅ SEGURIDAD — COOKIES Y SESIONES
# ============================================================
app.config['SESSION_COOKIE_HTTPONLY'] = True
app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'
app.config['SESSION_COOKIE_SECURE'] = os.environ.get('FLASK_ENV') != 'development'
app.config['PERMANENT_SESSION_LIFETIME'] = timedelta(hours=8)
app.config['MAX_CONTENT_LENGTH'] = 20 * 1024 * 1024  # 20 MB máximo por request

limiter = Limiter(get_remote_address, app=app, default_limits=[], storage_uri="memory://")

url = os.environ.get("SUPABASE_URL")
key = os.environ.get("SUPABASE_KEY")
supabase = create_client(url, key)

cloudinary.config(
    cloud_name=os.environ.get("CLOUDINARY_CLOUD_NAME"),
    api_key=os.environ.get("CLOUDINARY_API_KEY"),
    api_secret=os.environ.get("CLOUDINARY_API_SECRET")
)

# ============================================================
# ✅ TIPOS DE ARCHIVO PERMITIDOS (server-side)
# ============================================================
ALLOWED_EXTENSIONS = {'jpg', 'jpeg', 'png', 'webp', 'gif'}
ALLOWED_MIMETYPES = {'image/jpeg', 'image/png', 'image/webp', 'image/gif'}
MAX_FILE_SIZE_MB = 8

def archivo_permitido(archivo):
    """Valida extensión Y magic bytes del archivo."""
    if not archivo or not archivo.filename:
        return False
    ext = archivo.filename.rsplit('.', 1)[-1].lower() if '.' in archivo.filename else ''
    if ext not in ALLOWED_EXTENSIONS:
        return False
    header = archivo.read(12)
    archivo.seek(0)
    magic = {
        b'\xff\xd8\xff': 'jpeg',
        b'\x89PNG': 'png',
        b'RIFF': 'webp',
        b'GIF8': 'gif',
        b'GIF9': 'gif',
    }
    for sig, tipo in magic.items():
        if header.startswith(sig):
            return True
    return False

def limpiar_telefono(tel):
    """Limpia el teléfono para usar en URLs de WhatsApp."""
    if not tel:
        return ''
    return re.sub(r'[^\d+]', '', str(tel)).lstrip('+')

# ✅ Validación de inputs — helpers reutilizables
_EMAIL_REGEX = re.compile(r'^[^@\s]+@[^@\s]+\.[^@\s]+$')

def email_valido(email):
    """Devuelve True si el string tiene forma de email válida (o está vacío,
    ya que la mayoría de estos campos son opcionales)."""
    if not email:
        return True
    return bool(_EMAIL_REGEX.match(email.strip()))

_CLIENTE_ID_REGEX = re.compile(r'^[a-z0-9_-]{3,50}$')

def cliente_id_valido(cliente_id):
    """El id de cliente se usa directamente en URLs (/login/<id>, /kanban/<id>,
    etc.) — solo permitimos minúsculas, números, guion y guion bajo, 3-50
    caracteres, para evitar ids que rompan rutas o se presten a confusión."""
    return bool(_CLIENTE_ID_REGEX.match(cliente_id))

# ============================================================
# ✅ CSRF PROTECTION
# ============================================================
def generar_csrf_token():
    if 'csrf_token' not in session:
        session['csrf_token'] = secrets.token_hex(32)
    return session['csrf_token']

def verificar_csrf():
    token_form = request.form.get('csrf_token') or request.headers.get('X-CSRF-Token')
    token_session = session.get('csrf_token')
    if not token_form or not token_session or not secrets.compare_digest(token_form, token_session):
        log_accion('CSRF_FAIL', request.endpoint, get_remote_address())
        abort(403)

def csrf_valido():
    """
    ✅ Versión de verificar_csrf() que NO corta la ejecución — devuelve
    True/False. La usan login() y admin_login() para poder reaccionar con
    un mensaje amable y un token nuevo en vez de mandar al usuario a una
    pantalla muerta de "403 Acceso denegado" sin salida.
    """
    token_form = request.form.get('csrf_token') or request.headers.get('X-CSRF-Token')
    token_session = session.get('csrf_token')
    return bool(token_form and token_session and secrets.compare_digest(token_form, token_session))

app.jinja_env.globals['csrf_token'] = generar_csrf_token

# ============================================================
# ✅ LOGS DE ACCIONES CRÍTICAS
# ============================================================
def log_accion(accion, detalle='', ip='', cliente_id=''):
    try:
        ts = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        print(f"[LOG] {ts} | {accion} | cliente={cliente_id} | ip={ip} | {detalle}")
    except:
        pass

IDIOMA_NOMBRE_A_CODIGO = {
    'español': 'es', 'inglés': 'en', 'ingles': 'en',
    'francés': 'fr', 'frances': 'fr', 'alemán': 'de', 'aleman': 'de',
    'portugués': 'pt', 'portugues': 'pt', 'chino': 'zh',
    'es': 'es', 'en': 'en', 'fr': 'fr', 'de': 'de', 'pt': 'pt', 'zh': 'zh'
}

def get_cliente(cliente_id):
    try:
        resultado = supabase.table("clientes").select("*").eq("id", cliente_id).eq("activo", True).execute()
        if resultado.data:
            return resultado.data[0]
        return None
    except:
        return None

def get_idioma_default(vendedor):
    nombre = vendedor.get('idioma_default', 'español').lower()
    return IDIOMA_NOMBRE_A_CODIGO.get(nombre, 'es')

# ✅ Zona horaria usada si el cliente no tiene país configurado o no está en PAISES_TIMEZONE
TZ_POR_DEFECTO = "America/Guatemala"

def ahora_local_cliente(cliente):
    """
    Hora actual en la zona horaria del cliente (según su país), sin tzinfo.
    Las visitas se guardan con la hora que escribe el asesor (hora local),
    así que hay que compararlas con la hora local del cliente y no con la
    del servidor (que es UTC).
    """
    pais = (cliente or {}).get("pais", "")
    tz_name = PAISES_TIMEZONE.get(pais, TZ_POR_DEFECTO)
    try:
        return datetime.now(ZoneInfo(tz_name)).replace(tzinfo=None)
    except Exception:
        return datetime.now(ZoneInfo(TZ_POR_DEFECTO)).replace(tzinfo=None)

def _es_hash_de_password(valor):
    """True si el valor guardado ya es una contraseña cifrada (hash)."""
    return bool(valor) and (valor.startswith('scrypt:') or valor.startswith('pbkdf2:'))

def verificar_password(password_ingresada, password_guardada):
    if not password_guardada or not password_ingresada:
        return False
    if _es_hash_de_password(password_guardada):
        return check_password_hash(password_guardada, password_ingresada)
    # Cuenta antigua con contraseña en texto plano: se compara en bytes para que
    # una ñ o un acento no provoquen un error 500.
    return secrets.compare_digest(password_ingresada.encode('utf-8'),
                                  password_guardada.encode('utf-8'))

def migrar_password_si_es_texto_plano(tabla, fila_id, password_ingresada, password_guardada):
    """
    Si la contraseña guardada está en texto plano (cuenta antigua) y el inicio
    de sesión fue correcto, la reemplaza por su versión cifrada. Así las
    cuentas antiguas se van protegiendo solas, sin que nadie cambie nada.
    """
    if password_guardada and not _es_hash_de_password(password_guardada):
        try:
            supabase.table(tabla).update(
                {"password": generate_password_hash(password_ingresada)}
            ).eq("id", fila_id).execute()
            log_accion('PASSWORD_MIGRADA', f"tabla={tabla}", get_remote_address())
        except Exception as e:
            print(f"⚠️ No se pudo cifrar la contraseña ({tabla}): {e}")

def es_dueno():
    return session.get('cliente') and not session.get('asesor_id')

def puede_ver_todo():
    """
    ✅ Sistema de roles: dueño y gerente ven todos los leads/stats/propiedades
    de la inmobiliaria; un asesor normal solo ve lo suyo. Gestionar asesores
    (crear/desactivar/borrar) sigue siendo exclusivo del dueño — ver es_dueno().
    """
    if es_dueno():
        return True
    return session.get('asesor_rol') == 'gerente'

def get_asesores_de_cliente(cliente_id):
    try:
        resultado = supabase.table("asesores").select("*").eq("cliente_id", cliente_id).execute()
        asesores = resultado.data or []
        for a in asesores:
            v = a.get('activo', False)
            if isinstance(v, bool):
                a['activo'] = v
            elif isinstance(v, str):
                a['activo'] = v.lower() in ('true', '1', 'yes')
            else:
                a['activo'] = bool(v)
        return asesores
    except:
        return []

# ============================================================
# ✅ PLANES Y LÍMITES — la configuración vive en planes.py
# ============================================================
_PLAN_CACHE = {}
_PLAN_CACHE_TTL = 60  # segundos: evita consultar la base en cada clic

def get_plan_info(cliente_id):
    """
    Plan efectivo de un cliente (con caché de 60 s). Si algo falla, devuelve
    el plan abierto: ante un error nunca se castiga al cliente.
    """
    ahora = time.time()
    cached = _PLAN_CACHE.get(cliente_id)
    if cached and ahora - cached[0] < _PLAN_CACHE_TTL:
        return cached[1]
    info = calcular_plan_info(get_cliente(cliente_id))
    _PLAN_CACHE[cliente_id] = (ahora, info)
    return info

def invalidar_plan_cache(cliente_id=None):
    if cliente_id is None:
        _PLAN_CACHE.clear()
    else:
        _PLAN_CACHE.pop(cliente_id, None)

def contar_asesores_activos(cliente_id):
    try:
        r = supabase.table("asesores").select("id", count="exact") \
            .eq("cliente_id", cliente_id).eq("activo", True).execute()
        return r.count or 0
    except Exception:
        return 0

def contar_propiedades(cliente_id):
    try:
        r = supabase.table("propiedades").select("id", count="exact") \
            .eq("vendedor", cliente_id).execute()
        return r.count or 0
    except Exception:
        return 0

def _respuesta_bloqueo(cliente_id, clave, como_json):
    msg = mensaje_bloqueo(clave, session.get('idioma', 'es'))
    if como_json:
        return jsonify({"ok": False, "error": msg, "codigo": "plan"}), 403
    return redirect(url_for('mi_plan', cliente_id=cliente_id, bloqueado=clave))

def bloqueo_funcion(cliente_id, funcion, como_json=False):
    """Devuelve None si el plan incluye la función; si no, la respuesta que la bloquea."""
    if funcion in get_plan_info(cliente_id)['funciones']:
        return None
    return _respuesta_bloqueo(cliente_id, funcion, como_json)

def bloqueo_limite(cliente_id, recurso, como_json=False):
    """Devuelve None si todavía hay espacio; si no, la respuesta que bloquea."""
    info = get_plan_info(cliente_id)
    if info['limites'].get(recurso) is None:
        return None
    if recurso == 'asesores':
        uso = contar_asesores_activos(cliente_id)
    else:
        uso = contar_propiedades(cliente_id)
    if limite_alcanzado(info, recurso, uso):
        return _respuesta_bloqueo(cliente_id, f'limite_{recurso}', como_json)
    return None

# Rutas que responden JSON (para devolver un error legible en vez de redirigir)
ENDPOINTS_JSON = {'guardar_nota', 'actualizar_etapa', 'crear_visita', 'cancelar_visita',
                  'push_subscribe', 'push_unsubscribe'}
# Rutas que se permiten aunque el plan esté vencido (modo solo lectura)
ENDPOINTS_SIEMPRE_PERMITIDOS = {'push_unsubscribe'}

@app.context_processor
def inyectar_plan():
    """Deja `plan_info` disponible en todas las plantillas (para el rediseño)."""
    cid = session.get('cliente')
    if not cid:
        return {}
    return {'plan_info': get_plan_info(cid)}

# ============================================================
# ✅ MATCHING AUTOMÁTICO LEADS ↔ PROPIEDADES
# ============================================================
def buscar_leads_matching(propiedad, leads):
    matches = []
    precio_prop = float(propiedad.get('precio', 0) or 0)
    ubicacion_prop = (propiedad.get('ubicacion', '') or '').lower()
    palabras_ubicacion = [w for w in re.split(r'[\s,.-]+', ubicacion_prop) if len(w) > 2]

    for lead in leads:
        clasificacion = lead.get('clasificacion', '')
        if 'CLIENTE' in clasificacion:
            continue
        score_match = 0
        zona_lead = (lead.get('zona_interes', '') or '').lower()
        if zona_lead and ubicacion_prop:
            palabras_zona = [w for w in re.split(r'[\s,.-]+', zona_lead) if len(w) > 2]
            for palabra in palabras_zona:
                if palabra in ubicacion_prop:
                    score_match += 40
                    break
            for palabra in palabras_ubicacion:
                if palabra in zona_lead:
                    score_match += 30
                    break
        try:
            presupuesto_lead = float(re.sub(r'[^\d.]', '', str(lead.get('presupuesto', 0) or 0)))
            if presupuesto_lead > 0 and precio_prop > 0:
                ratio = precio_prop / presupuesto_lead
                if 0.7 <= ratio <= 1.0:
                    score_match += 50
                elif 1.0 < ratio <= 1.2:
                    score_match += 30
                elif 0.5 <= ratio < 0.7:
                    score_match += 20
        except:
            pass
        if score_match >= 30:
            lead['score_match'] = score_match
            matches.append(lead)

    matches.sort(key=lambda x: (x.get('score_match', 0), x.get('score', 0)), reverse=True)
    return matches[:10]

# ============================================================
# ✅ SCORE DE CALIDAD DEL LISTADO
# ============================================================
def _parsear_imagenes_prop(propiedad):
    try:
        parsed = json.loads(propiedad.get('imagen_url') or '[]')
        return parsed if isinstance(parsed, list) else []
    except Exception:
        return []

def calcular_score_propiedad(propiedad, propiedades_misma_zona, leads_activos):
    """
    Da un score 0-100 de qué tan lista está una propiedad para venderse rápido,
    y devuelve además las 1-2 mejoras más importantes a hacer. Cuatro factores:
    fotos, descripción, specs completos, y precio vs otras propiedades de la
    misma zona (comparando precio por m² cuando hay suficientes datos), más
    cuántos leads activos le hacen match ahora mismo.
    """
    sugerencias = []

    # Fotos — hasta 25 pts
    n_fotos = len(_parsear_imagenes_prop(propiedad))
    if n_fotos == 0:
        fotos_pts = 0
        sugerencias.append(('fotos', 0, 'Sin fotos — las propiedades con fotos reciben muchas más consultas.'))
    elif n_fotos <= 2:
        fotos_pts = 12
        sugerencias.append(('fotos', 12, f'Solo tiene {n_fotos} foto(s) — agrega al menos 5 para verse más completa.'))
    elif n_fotos <= 4:
        fotos_pts = 19
    else:
        fotos_pts = 25

    # Descripción — hasta 15 pts
    desc = (propiedad.get('descripcion') or '').strip()
    if not desc:
        desc_pts = 0
        sugerencias.append(('descripcion', 0, 'No tiene descripción — agrega detalles que ayuden a vender.'))
    elif len(desc) < 60:
        desc_pts = 8
        sugerencias.append(('descripcion', 8, 'La descripción es muy corta — amplíala con más detalles.'))
    else:
        desc_pts = 15

    # Specs completos — hasta 15 pts (5 c/u)
    specs_pts = 0
    faltantes = []
    if propiedad.get('habitaciones'): specs_pts += 5
    else: faltantes.append('habitaciones')
    if propiedad.get('banos'): specs_pts += 5
    else: faltantes.append('baños')
    if propiedad.get('metros2'): specs_pts += 5
    else: faltantes.append('metros²')
    if faltantes:
        sugerencias.append(('specs', specs_pts, f'Falta indicar: {", ".join(faltantes)}.'))

    # Precio vs zona — hasta 25 pts (neutral si no hay suficiente base de comparación)
    precio = float(propiedad.get('precio', 0) or 0)
    metros2 = float(propiedad.get('metros2', 0) or 0)
    otras_con_m2 = [
        p for p in propiedades_misma_zona
        if p.get('id') != propiedad.get('id') and float(p.get('metros2', 0) or 0) > 0 and float(p.get('precio', 0) or 0) > 0
    ]
    if metros2 > 0 and precio > 0 and len(otras_con_m2) >= 1:
        precio_m2 = precio / metros2
        precios_m2_otras = [float(p['precio']) / float(p['metros2']) for p in otras_con_m2]
        promedio_zona = sum(precios_m2_otras) / len(precios_m2_otras)
        ratio = precio_m2 / promedio_zona if promedio_zona > 0 else 1
        if ratio <= 1.05:
            precio_pts = 25
        elif ratio <= 1.15:
            precio_pts = 18
        elif ratio <= 1.30:
            precio_pts = 10
            sugerencias.append(('precio', 10, 'El precio por m² está por encima del promedio de tu zona — considera ajustarlo.'))
        else:
            precio_pts = 0
            sugerencias.append(('precio', 0, 'El precio por m² está muy por encima del resto de tu inventario en esa zona.'))
    else:
        precio_pts = 13  # neutral — no hay suficiente base de comparación

    # Leads que le hacen match ahora — hasta 20 pts
    matches = buscar_leads_matching(propiedad, leads_activos)
    n_matches = len(matches)
    if n_matches == 0:
        leads_pts = 0
        sugerencias.append(('leads', 0, 'Ningún lead activo hace match — revisa si el precio o zona limitan el alcance.'))
    elif n_matches <= 2:
        leads_pts = 10
    else:
        leads_pts = 20

    total = fotos_pts + desc_pts + specs_pts + precio_pts + leads_pts
    sugerencias.sort(key=lambda s: s[1])  # las de menor puntaje primero (más urgentes)
    top_sugerencias = [s[2] for s in sugerencias[:2]]

    return {
        'score': int(total),
        'sugerencias': top_sugerencias,
        'leads_match': n_matches,
    }

@app.route("/matching/<cliente_id>/<int:prop_id>")
def matching_propiedad(cliente_id, prop_id):
    id_clean = cliente_id.lower()
    if session.get("cliente") != id_clean:
        return jsonify({"ok": False, "error": "No autorizado"}), 403
    bloqueo = bloqueo_funcion(id_clean, 'matching', como_json=True)
    if bloqueo:
        return bloqueo
    try:
        prop_r = supabase.table("propiedades").select("*").eq("id", prop_id).eq("vendedor", id_clean).execute()
        if not prop_r.data:
            return jsonify({"ok": False, "error": "Propiedad no encontrada"}), 404
        propiedad = prop_r.data[0]
        leads_r = supabase.table("leads").select("*").eq("vendedor", id_clean).execute()
        leads = leads_r.data or []
        matches = buscar_leads_matching(propiedad, leads)
        vendedor = get_cliente(id_clean)
        wa = vendedor.get('whatsapp', '') if vendedor else ''
        return jsonify({
            "ok": True,
            "propiedad": {
                "titulo": propiedad.get('titulo', ''),
                "precio": float(propiedad.get('precio', 0)),
                "ubicacion": propiedad.get('ubicacion', '')
            },
            "total": len(matches),
            "leads": [{
                "id": l.get('id'),
                "nombre": l.get('nombre', ''),
                "telefono": l.get('telefono', ''),
                "zona_interes": l.get('zona_interes', ''),
                "presupuesto": l.get('presupuesto', ''),
                "temperatura": l.get('temperatura', ''),
                "score": l.get('score', 0),
                "score_match": l.get('score_match', 0),
                "whatsapp_url": f"https://wa.me/{limpiar_telefono(l.get('telefono',''))}?text={_encode_wa_msg(l, propiedad)}"
            } for l in matches],
            "whatsapp_empresa": wa
        })
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500

def buscar_propiedades_para_lead(lead, propiedades):
    """
    Igual que buscar_leads_matching pero al revés: dado UN lead, devuelve
    las propiedades de su inmobiliaria ordenadas por qué tan bien encajan
    con su zona de interés y presupuesto. Usado en el portal del prospecto.
    """
    matches = []
    zona_lead = (lead.get('zona_interes', '') or '').lower()
    palabras_zona = [w for w in re.split(r'[\s,.-]+', zona_lead) if len(w) > 2]
    try:
        presupuesto_lead = float(re.sub(r'[^\d.]', '', str(lead.get('presupuesto', 0) or 0)))
    except:
        presupuesto_lead = 0

    for propiedad in propiedades:
        score_match = 0
        ubicacion_prop = (propiedad.get('ubicacion', '') or '').lower()
        precio_prop = float(propiedad.get('precio', 0) or 0)

        if zona_lead and ubicacion_prop:
            palabras_ubicacion = [w for w in re.split(r'[\s,.-]+', ubicacion_prop) if len(w) > 2]
            for palabra in palabras_zona:
                if palabra in ubicacion_prop:
                    score_match += 40
                    break
            for palabra in palabras_ubicacion:
                if palabra in zona_lead:
                    score_match += 30
                    break

        if presupuesto_lead > 0 and precio_prop > 0:
            ratio = precio_prop / presupuesto_lead
            if 0.7 <= ratio <= 1.0:
                score_match += 50
            elif 1.0 < ratio <= 1.2:
                score_match += 30
            elif 0.5 <= ratio < 0.7:
                score_match += 20

        propiedad_copia = dict(propiedad)
        propiedad_copia['score_match'] = score_match
        matches.append(propiedad_copia)

    matches.sort(key=lambda x: x.get('score_match', 0), reverse=True)
    return matches[:9]

def get_o_crear_token_portal(lead):
    """Devuelve el token_portal del lead; si no tiene, lo genera y lo guarda."""
    if lead.get("token_portal"):
        return lead["token_portal"]
    nuevo_token = secrets.token_urlsafe(24)
    supabase.table("leads").update({"token_portal": nuevo_token}).eq("id", lead["id"]).execute()
    return nuevo_token

def _encode_wa_msg(lead, propiedad):
    import urllib.parse
    nombre = lead.get('nombre', '').split()[0]
    titulo = propiedad.get('titulo', '')
    precio = float(propiedad.get('precio', 0))
    ubicacion = propiedad.get('ubicacion', '')
    msg = f"Hola {nombre}, tengo una propiedad que podría interesarte: {titulo} en {ubicacion} por ${precio:,.0f}. ¿Te gustaría conocer más detalles?"
    return urllib.parse.quote(msg)

def generar_respuesta_sugerida(lead, lang='es'):
    nombre = lead.get('nombre', 'el cliente').split()[0]
    zona = lead.get('zona_interes', 'la zona de interés')
    temperatura = lead.get('temperatura', 'FRIO')
    clasificacion = lead.get('clasificacion', '')
    fecha_str = lead.get('fecha', '')
    try:
        presupuesto = float(re.sub(r'[^\d.]', '', str(lead.get('presupuesto', 0))))
    except:
        presupuesto = 0
    dias = 0
    if fecha_str:
        try:
            fecha = datetime.strptime(fecha_str.split(" ")[0], "%Y-%m-%d")
            dias = (datetime.now() - fecha).days
        except:
            dias = 0
    if presupuesto >= 1000000:
        p = f"${presupuesto/1000000:.1f}M"
    elif presupuesto >= 1000:
        p = f"${presupuesto/1000:.0f}K"
    else:
        p = f"${presupuesto:.0f}" if presupuesto > 0 else ""

    T = {
        'es': {
            'cliente': [
                {'titulo': '💎 Referidos (recomendado)', 'msg': f"Hola {nombre}, espero que todo vaya excelente con su propiedad. ¿Conoce a alguien buscando en {zona}? Con gusto le atiendo con la misma dedicación."},
                {'titulo': '🏠 Nueva oportunidad', 'msg': f"Hola {nombre}, acaba de entrar una propiedad exclusiva en {zona} que creo le puede interesar a usted o a alguien de su círculo. ¿Le cuento?"},
                {'titulo': '✅ Check-in', 'msg': f"Hola {nombre}, ¿cómo va todo con su propiedad? Solo quería saludar y recordarle que sigo disponible para cualquier consulta futura."},
            ],
            'nuevo': [
                {'titulo': '⚡ Velocidad (recomendado)', 'msg': f"¡Hola {nombre}! Acabo de ver tu consulta sobre propiedades en {zona}. Tengo opciones perfectas para ti. ¿Tienes 5 minutos ahora?"},
                {'titulo': '💬 Consultivo', 'msg': f"Hola {nombre}, vi tu interés en propiedades en {zona}. Antes de enviarte opciones, ¿me puedes contar un poco más sobre lo que buscas?"},
                {'titulo': '📸 Propuesta directa', 'msg': f"Hola {nombre}! Tengo 3 propiedades en {zona} que podrían encajar con lo que buscas. ¿Te las envío ahora mismo con fotos y precios?"},
            ],
            'dia1_caliente': [
                {'titulo': '🔥 Llamada directa (recomendado)', 'msg': f"Hola {nombre}, le contacto porque ayer vi su interés en {zona} y hoy recibimos una propiedad que encaja perfectamente con {p}. ¿Le puedo enviar los detalles?"},
                {'titulo': '🏠 Agendar visita', 'msg': f"Hola {nombre}! Tengo propiedades en {zona} listas para visitar esta semana. ¿Cuándo le queda bien?"},
                {'titulo': '💎 Exclusividad', 'msg': f"Hola {nombre}, tengo una propiedad en {zona} que acaba de entrar al mercado. Con su presupuesto de {p} encaja perfecto. ¿Le interesa verla primero?"},
            ],
            'dias3': [
                {'titulo': '📬 Micro-compromiso (recomendado)', 'msg': f"Hola {nombre}, ¿le puedo enviar 2-3 opciones en {zona} con fotos ahora mismo? Sin compromiso."},
                {'titulo': '💎 Alto valor', 'msg': f"Hola {nombre}, con un presupuesto de {p} en {zona} tiene acceso a propiedades con excelente potencial. Tengo 2 opciones exclusivas. ¿Las revisamos?"},
                {'titulo': '📞 Cita rápida', 'msg': f"Hola {nombre}, ¿me permite 10 minutos esta semana? Tengo opciones nuevas en {zona}. ¿Cuándo le queda bien?"},
            ],
            'dias7': [
                {'titulo': '🔄 Nuevo contexto (recomendado)', 'msg': f"Hola {nombre}, ¿cómo está? El mercado en {zona} cambió esta semana — bajaron 2 propiedades de precio. ¿Sigue buscando?"},
                {'titulo': '❓ Pregunta honesta', 'msg': f"Hola {nombre}, ¿sigue interesado en propiedades en {zona} o sus planes cambiaron?"},
                {'titulo': '📸 Novedad', 'msg': f"Hola {nombre}! Acaba de entrar una propiedad en {zona} que me recordó a lo que buscaba. ¿Se la muestro?"},
            ],
            'dias14': [
                {'titulo': '⏰ FOMO (recomendado)', 'msg': f"Hola {nombre}, una propiedad en {zona} recibió una oferta hoy. Antes de que se cierre, ¿le gustaría verla?"},
                {'titulo': '📞 Llamada directa', 'msg': f"Hola {nombre}, ¿podemos hablar 5 minutos? Tengo algo en {zona} dentro de {p} que creo le va a gustar."},
                {'titulo': '💰 Precio bajó', 'msg': f"Hola {nombre}, buenas noticias — una propiedad en {zona} bajó de precio. ¿Le interesa verla?"},
            ],
            'dias30': [
                {'titulo': '🔄 Reactivación honesta (recomendado)', 'msg': f"Hola {nombre}, ¿sigue considerando una propiedad en {zona} o sus planes cambiaron?"},
                {'titulo': '🆕 Ángulo nuevo', 'msg': f"Hola {nombre}, han entrado propiedades nuevas en {zona}. ¿Vale la pena que le envíe algunas opciones?"},
                {'titulo': '🤝 Sin presión', 'msg': f"Hola {nombre}, no le escribo para venderle nada — solo para saber si puedo serle útil en {zona}."},
            ],
            'ultimo': [
                {'titulo': '📊 Última oportunidad (recomendado)', 'msg': f"Hola {nombre}, le escribo por última vez. Si todavía busca en {zona}, estoy aquí."},
                {'titulo': '🚪 Puerta abierta', 'msg': f"Hola {nombre}, cuando retome su búsqueda en {zona}, con gusto le ayudo."},
                {'titulo': '🎯 Referidos', 'msg': f"Hola {nombre}, ¿conoce a alguien que esté buscando en {zona}? Con gusto le atiendo."},
            ],
        },
        'en': {
            'cliente': [
                {'titulo': '💎 Referrals (recommended)', 'msg': f"Hi {nombre}, hope everything is great with your property. Do you know anyone looking in {zona}?"},
                {'titulo': '🏠 New opportunity', 'msg': f"Hi {nombre}, a new exclusive property just came in at {zona}. Want me to share the details?"},
                {'titulo': '✅ Check-in', 'msg': f"Hi {nombre}, how's everything going? Just wanted to remind you I'm always available."},
            ],
            'nuevo': [
                {'titulo': '⚡ Speed (recommended)', 'msg': f"Hi {nombre}! I just saw your inquiry about properties in {zona}. Do you have 5 minutes?"},
                {'titulo': '💬 Consultative', 'msg': f"Hi {nombre}, I saw your interest in {zona}. Could you tell me more about what you're looking for?"},
                {'titulo': '📸 Direct proposal', 'msg': f"Hi {nombre}! I have 3 properties in {zona} that might fit. Want me to send them with photos?"},
            ],
            'dia1_caliente': [
                {'titulo': '🔥 Direct (recommended)', 'msg': f"Hi {nombre}, we got a property in {zona} that fits perfectly within {p}. Can I send details?"},
                {'titulo': '🏠 Schedule visit', 'msg': f"Hi {nombre}! I have properties in {zona} ready to visit. When works for you?"},
                {'titulo': '💎 Exclusivity', 'msg': f"Hi {nombre}, I have an unlisted property in {zona} within {p}. Want to see it first?"},
            ],
            'dias3': [
                {'titulo': '📬 Micro-commitment (recommended)', 'msg': f"Hi {nombre}, can I send 2-3 options in {zona} with photos? No commitment."},
                {'titulo': '💎 High value', 'msg': f"Hi {nombre}, with {p} in {zona} you have access to great properties. Want to review them?"},
                {'titulo': '📞 Quick call', 'msg': f"Hi {nombre}, can I have 10 minutes this week? New options in {zona} that you'll like."},
            ],
            'dias7': [
                {'titulo': '🔄 New context (recommended)', 'msg': f"Hi {nombre}, the market in {zona} changed this week — 2 properties dropped in price. Still looking?"},
                {'titulo': '❓ Honest question', 'msg': f"Hi {nombre}, are you still interested in {zona} or have your plans changed?"},
                {'titulo': '📸 New listing', 'msg': f"Hi {nombre}! A property just came in {zona} that reminded me of what you were looking for."},
            ],
            'dias14': [
                {'titulo': '⏰ FOMO (recommended)', 'msg': f"Hi {nombre}, a property in {zona} I had in mind for you received an offer today. Want to see it?"},
                {'titulo': '📞 Direct call', 'msg': f"Hi {nombre}, could we talk 5 minutes? I have something in {zona} within {p} you'll like."},
                {'titulo': '💰 Price dropped', 'msg': f"Hi {nombre}, good news — a property in {zona} dropped in price. Interested?"},
            ],
            'dias30': [
                {'titulo': '🔄 Honest reactivation (recommended)', 'msg': f"Hi {nombre}, are you still considering a property in {zona}?"},
                {'titulo': '🆕 New angle', 'msg': f"Hi {nombre}, new properties came in {zona}. Worth sending some options?"},
                {'titulo': '🤝 No pressure', 'msg': f"Hi {nombre}, just checking if I can help with anything in {zona}."},
            ],
            'ultimo': [
                {'titulo': '📊 Last message (recommended)', 'msg': f"Hi {nombre}, this is my last message. If you're still looking in {zona}, I'm here."},
                {'titulo': '🚪 Open door', 'msg': f"Hi {nombre}, whenever you resume your search in {zona}, I'll be happy to help."},
                {'titulo': '🎯 Referrals', 'msg': f"Hi {nombre}, do you know anyone looking in {zona}? I'd be glad to help them."},
            ],
        },
        'fr': {
            'cliente': [
                {'titulo': '💎 Références (recommandé)', 'msg': f"Bonjour {nombre}, connaissez-vous quelqu'un cherchant à {zona}?"},
                {'titulo': '🏠 Nouvelle opportunité', 'msg': f"Bonjour {nombre}, une propriété vient d'arriver à {zona}. Vous en parle?"},
                {'titulo': '✅ Prise de nouvelles', 'msg': f"Bonjour {nombre}, comment se passe tout? Je reste disponible pour toute question."},
            ],
            'nuevo': [
                {'titulo': '⚡ Rapidité (recommandé)', 'msg': f"Bonjour {nombre}! Je viens de voir votre demande pour {zona}. Avez-vous 5 minutes?"},
                {'titulo': '💬 Consultatif', 'msg': f"Bonjour {nombre}, que recherchez-vous exactement à {zona}?"},
                {'titulo': '📸 Proposition directe', 'msg': f"Bonjour {nombre}! J'ai 3 propriétés à {zona}. Je vous les envoie avec photos?"},
            ],
            'dia1_caliente': [
                {'titulo': '🔥 Direct (recommandé)', 'msg': f"Bonjour {nombre}, une propriété à {zona} correspond parfaitement à {p}. Je vous envoie les détails?"},
                {'titulo': '🏠 Visite', 'msg': f"Bonjour {nombre}! Propriétés disponibles à {zona} cette semaine. Quand êtes-vous libre?"},
                {'titulo': '💎 Exclusivité', 'msg': f"Bonjour {nombre}, propriété exclusive à {zona} dans {p}. Vous voulez la voir en premier?"},
            ],
            'dias3': [
                {'titulo': '📬 Engagement (recommandé)', 'msg': f"Bonjour {nombre}, je vous envoie 2-3 options à {zona} avec photos? Sans engagement."},
                {'titulo': '💎 Valeur', 'msg': f"Bonjour {nombre}, avec {p} à {zona} vous avez accès à d'excellentes propriétés."},
                {'titulo': '📞 Appel', 'msg': f"Bonjour {nombre}, 10 minutes cette semaine? Nouvelles options à {zona}."},
            ],
            'dias7': [
                {'titulo': '🔄 Contexte (recommandé)', 'msg': f"Bonjour {nombre}, le marché à {zona} a changé — 2 propriétés ont baissé. Vous cherchez encore?"},
                {'titulo': '❓ Honnête', 'msg': f"Bonjour {nombre}, êtes-vous toujours intéressé par {zona}?"},
                {'titulo': '📸 Nouveau', 'msg': f"Bonjour {nombre}! Une propriété à {zona} vient d'arriver. Je vous la montre?"},
            ],
            'dias14': [
                {'titulo': '⏰ FOMO (recommandé)', 'msg': f"Bonjour {nombre}, une propriété à {zona} a reçu une offre. Souhaitez-vous la voir?"},
                {'titulo': '📞 Appel direct', 'msg': f"Bonjour {nombre}, 5 minutes cette semaine? J'ai quelque chose à {zona} dans {p}."},
                {'titulo': '💰 Prix baissé', 'msg': f"Bonjour {nombre}, une propriété à {zona} a baissé de prix. Intéressé?"},
            ],
            'dias30': [
                {'titulo': '🔄 Réactivation (recommandé)', 'msg': f"Bonjour {nombre}, envisagez-vous toujours une propriété à {zona}?"},
                {'titulo': '🆕 Angle nouveau', 'msg': f"Bonjour {nombre}, nouvelles propriétés à {zona}. Je vous envoie des options?"},
                {'titulo': '🤝 Sans pression', 'msg': f"Bonjour {nombre}, puis-je vous aider pour quelque chose à {zona}?"},
            ],
            'ultimo': [
                {'titulo': '📊 Dernier message (recommandé)', 'msg': f"Bonjour {nombre}, dernier message. Si vous cherchez encore à {zona}, je suis là."},
                {'titulo': '🚪 Porte ouverte', 'msg': f"Bonjour {nombre}, quand vous reprendrez votre recherche à {zona}, je serai là."},
                {'titulo': '🎯 Références', 'msg': f"Bonjour {nombre}, connaissez-vous quelqu'un cherchant à {zona}?"},
            ],
        },
        'de': {
            'cliente': [
                {'titulo': '💎 Empfehlungen (empfohlen)', 'msg': f"Hallo {nombre}, kennen Sie jemanden, der in {zona} sucht?"},
                {'titulo': '🏠 Neue Gelegenheit', 'msg': f"Hallo {nombre}, eine Immobilie in {zona} ist gerade auf den Markt. Details?"},
                {'titulo': '✅ Check-in', 'msg': f"Hallo {nombre}, wie läuft alles? Ich stehe jederzeit zur Verfügung."},
            ],
            'nuevo': [
                {'titulo': '⚡ Schnell (empfohlen)', 'msg': f"Hallo {nombre}! Ihre Anfrage für {zona} gesehen. Haben Sie 5 Minuten?"},
                {'titulo': '💬 Beratend', 'msg': f"Hallo {nombre}, was genau suchen Sie in {zona}?"},
                {'titulo': '📸 Direktes Angebot', 'msg': f"Hallo {nombre}! 3 Immobilien in {zona}. Soll ich sie mit Fotos schicken?"},
            ],
            'dia1_caliente': [
                {'titulo': '🔥 Direkt (empfohlen)', 'msg': f"Hallo {nombre}, eine Immobilie in {zona} passt perfekt zu {p}. Details schicken?"},
                {'titulo': '🏠 Besichtigung', 'msg': f"Hallo {nombre}! Immobilien in {zona} diese Woche verfügbar. Wann haben Sie Zeit?"},
                {'titulo': '💎 Exklusiv', 'msg': f"Hallo {nombre}, exklusive Immobilie in {zona} für {p}. Zuerst sehen?"},
            ],
            'dias3': [
                {'titulo': '📬 Commitment (empfohlen)', 'msg': f"Hallo {nombre}, 2-3 Optionen in {zona} mit Fotos? Ohne Verpflichtung."},
                {'titulo': '💎 Wert', 'msg': f"Hallo {nombre}, mit {p} in {zona} haben Sie Zugang zu tollen Immobilien."},
                {'titulo': '📞 Anruf', 'msg': f"Hallo {nombre}, 10 Minuten diese Woche? Neue Optionen in {zona}."},
            ],
            'dias7': [
                {'titulo': '🔄 Kontext (empfohlen)', 'msg': f"Hallo {nombre}, der Markt in {zona} hat sich verändert — 2 Preise gefallen. Suchen Sie noch?"},
                {'titulo': '❓ Ehrlich', 'msg': f"Hallo {nombre}, interessieren Sie sich noch für {zona}?"},
                {'titulo': '📸 Neuheit', 'msg': f"Hallo {nombre}! Eine Immobilie in {zona} ist gerade reingekommen. Zeigen?"},
            ],
            'dias14': [
                {'titulo': '⏰ FOMO (empfohlen)', 'msg': f"Hallo {nombre}, eine Immobilie in {zona} hat ein Angebot erhalten. Sehen?"},
                {'titulo': '📞 Direkter Anruf', 'msg': f"Hallo {nombre}, 5 Minuten diese Woche? Etwas in {zona} für {p}."},
                {'titulo': '💰 Preis gesunken', 'msg': f"Hallo {nombre}, eine Immobilie in {zona} ist günstiger geworden. Interesse?"},
            ],
            'dias30': [
                {'titulo': '🔄 Reaktivierung (empfohlen)', 'msg': f"Hallo {nombre}, denken Sie noch an eine Immobilie in {zona}?"},
                {'titulo': '🆕 Neuer Ansatz', 'msg': f"Hallo {nombre}, neue Immobilien in {zona}. Optionen schicken?"},
                {'titulo': '🤝 Kein Druck', 'msg': f"Hallo {nombre}, kann ich Ihnen bei etwas in {zona} helfen?"},
            ],
            'ultimo': [
                {'titulo': '📊 Letzte Nachricht (empfohlen)', 'msg': f"Hallo {nombre}, letzte Nachricht. Falls Sie noch in {zona} suchen, bin ich hier."},
                {'titulo': '🚪 Offene Tür', 'msg': f"Hallo {nombre}, wenn Sie Ihre Suche in {zona} wieder aufnehmen, helfe ich gerne."},
                {'titulo': '🎯 Empfehlungen', 'msg': f"Hallo {nombre}, kennen Sie jemanden, der in {zona} sucht?"},
            ],
        },
        'pt': {
            'cliente': [
                {'titulo': '💎 Indicações (recomendado)', 'msg': f"Olá {nombre}, conhece alguém buscando em {zona}?"},
                {'titulo': '🏠 Nova oportunidade', 'msg': f"Olá {nombre}, chegou um imóvel em {zona}. Quero te contar?"},
                {'titulo': '✅ Check-in', 'msg': f"Olá {nombre}, tudo bem? Continuo disponível para qualquer dúvida."},
            ],
            'nuevo': [
                {'titulo': '⚡ Velocidade (recomendado)', 'msg': f"Olá {nombre}! Vi sua consulta sobre {zona}. Tem 5 minutos?"},
                {'titulo': '💬 Consultivo', 'msg': f"Olá {nombre}, o que você procura exatamente em {zona}?"},
                {'titulo': '📸 Proposta direta', 'msg': f"Olá {nombre}! Tenho 3 imóveis em {zona}. Te envio com fotos?"},
            ],
            'dia1_caliente': [
                {'titulo': '🔥 Direto (recomendado)', 'msg': f"Olá {nombre}, temos um imóvel em {zona} que encaixa em {p}. Posso enviar detalhes?"},
                {'titulo': '🏠 Visita', 'msg': f"Olá {nombre}! Imóveis em {zona} disponíveis esta semana. Quando fica bom?"},
                {'titulo': '💎 Exclusivo', 'msg': f"Olá {nombre}, imóvel exclusivo em {zona} dentro de {p}. Quer ver primeiro?"},
            ],
            'dias3': [
                {'titulo': '📬 Compromisso (recomendado)', 'msg': f"Olá {nombre}, posso te enviar 2-3 opções em {zona} com fotos? Sem compromisso."},
                {'titulo': '💎 Alto valor', 'msg': f"Olá {nombre}, com {p} em {zona} você tem acesso a ótimos imóveis."},
                {'titulo': '📞 Ligação', 'msg': f"Olá {nombre}, 10 minutos esta semana? Novas opções em {zona}."},
            ],
            'dias7': [
                {'titulo': '🔄 Contexto (recomendado)', 'msg': f"Olá {nombre}, o mercado em {zona} mudou — 2 imóveis baixaram. Ainda procurando?"},
                {'titulo': '❓ Honesto', 'msg': f"Olá {nombre}, ainda tem interesse em {zona}?"},
                {'titulo': '📸 Novidade', 'msg': f"Olá {nombre}! Um imóvel em {zona} acabou de entrar. Te mostro?"},
            ],
            'dias14': [
                {'titulo': '⏰ FOMO (recomendado)', 'msg': f"Olá {nombre}, um imóvel em {zona} recebeu proposta hoje. Gostaria de ver?"},
                {'titulo': '📞 Direto', 'msg': f"Olá {nombre}, 5 minutos esta semana? Tenho algo em {zona} dentro de {p}."},
                {'titulo': '💰 Preço caiu', 'msg': f"Olá {nombre}, um imóvel em {zona} baixou de preço. Interesse?"},
            ],
            'dias30': [
                {'titulo': '🔄 Reativação (recomendado)', 'msg': f"Olá {nombre}, ainda pensa em um imóvel em {zona}?"},
                {'titulo': '🆕 Novo ângulo', 'msg': f"Olá {nombre}, chegaram imóveis novos em {zona}. Vale enviar opções?"},
                {'titulo': '🤝 Sem pressão', 'msg': f"Olá {nombre}, posso ser útil com algo em {zona}?"},
            ],
            'ultimo': [
                {'titulo': '📊 Última mensagem (recomendado)', 'msg': f"Olá {nombre}, última mensagem. Se ainda procura em {zona}, estou aqui."},
                {'titulo': '🚪 Porta aberta', 'msg': f"Olá {nombre}, quando retomar sua busca em {zona}, terei prazer em ajudar."},
                {'titulo': '🎯 Indicações', 'msg': f"Olá {nombre}, conhece alguém buscando em {zona}?"},
            ],
        },
        'zh': {
            'cliente': [
                {'titulo': '💎 推荐（推荐）', 'msg': f"您好 {nombre}，您认识在{zona}找房的人吗？"},
                {'titulo': '🏠 新机会', 'msg': f"您好 {nombre}，{zona}刚来了一套房产，要我告诉您详情吗？"},
                {'titulo': '✅ 问候', 'msg': f"您好 {nombre}，一切都好吗？我随时可以为您服务。"},
            ],
            'nuevo': [
                {'titulo': '⚡ 速度（推荐）', 'msg': f"您好 {nombre}！看到您在{zona}找房。您现在有5分钟吗？"},
                {'titulo': '💬 顾问式', 'msg': f"您好 {nombre}，您在{zona}具体找什么类型的房产？"},
                {'titulo': '📸 直接提案', 'msg': f"您好 {nombre}！我在{zona}有3套房产。现在发给您带照片的信息吗？"},
            ],
            'dia1_caliente': [
                {'titulo': '🔥 直接（推荐）', 'msg': f"您好 {nombre}，{zona}有一套在{p}预算内的房产。我发详情给您？"},
                {'titulo': '🏠 参观', 'msg': f"您好 {nombre}！{zona}本周有房产可以参观。什么时候方便？"},
                {'titulo': '💎 独家', 'msg': f"您好 {nombre}，{zona}有一套独家房产在{p}内。想第一个看吗？"},
            ],
            'dias3': [
                {'titulo': '📬 微承诺（推荐）', 'msg': f"您好 {nombre}，发给您{zona}的2-3个带照片的选项？没有义务。"},
                {'titulo': '💎 高价值', 'msg': f"您好 {nombre}，凭借{p}在{zona}您可以获得很好的房产。"},
                {'titulo': '📞 通话', 'msg': f"您好 {nombre}，这周能给我10分钟吗？{zona}有新选项。"},
            ],
            'dias7': [
                {'titulo': '🔄 新背景（推荐）', 'msg': f"您好 {nombre}，{zona}市场本周变化——2套降价。您还在找吗？"},
                {'titulo': '❓ 诚实', 'msg': f"您好 {nombre}，您还对{zona}感兴趣吗？"},
                {'titulo': '📸 新房源', 'msg': f"您好 {nombre}！{zona}刚来了新房产。我给您看吗？"},
            ],
            'dias14': [
                {'titulo': '⏰ 紧迫（推荐）', 'msg': f"您好 {nombre}，{zona}一套房产今天收到报价。想看吗？"},
                {'titulo': '📞 通话', 'msg': f"您好 {nombre}，这周5分钟？{zona}有适合{p}的房产。"},
                {'titulo': '💰 降价', 'msg': f"您好 {nombre}，{zona}一套房产降价了。有兴趣吗？"},
            ],
            'dias30': [
                {'titulo': '🔄 重新激活（推荐）', 'msg': f"您好 {nombre}，您还在考虑{zona}的房产吗？"},
                {'titulo': '🆕 新角度', 'msg': f"您好 {nombre}，{zona}来了新房产。发些选项给您吗？"},
                {'titulo': '🤝 无压力', 'msg': f"您好 {nombre}，我能在{zona}方面为您提供帮助吗？"},
            ],
            'ultimo': [
                {'titulo': '📊 最后消息（推荐）', 'msg': f"您好 {nombre}，这是最后一条消息。如果还在{zona}找，我在这里。"},
                {'titulo': '🚪 开放', 'msg': f"您好 {nombre}，当您恢复在{zona}的搜索时，我很乐意帮助。"},
                {'titulo': '🎯 推荐', 'msg': f"您好 {nombre}，您认识在{zona}找房的人吗？"},
            ],
        },
    }
    t = T.get(lang, T['es'])
    if 'CLIENTE' in clasificacion: return t['cliente']
    if dias == 0: return t['nuevo']
    if dias <= 1 and temperatura in ['MUY_CALIENTE', 'CALIENTE']: return t['dia1_caliente']
    if dias <= 3: return t['dias3']
    if dias <= 7: return t['dias7']
    if dias <= 14: return t['dias14']
    if dias <= 30: return t['dias30']
    return t['ultimo']

def job_seguimiento_automatico():
    print(f"🔄 [{datetime.now().strftime('%Y-%m-%d %H:%M')}] Ejecutando seguimiento automático...")
    try:
        hace_3_dias = (datetime.now() - timedelta(days=3)).strftime("%Y-%m-%d")
        resultado = supabase.table("leads").select("*") \
            .eq("seguimiento_enviado", False) \
            .not_.is_("email", "null") \
            .not_.ilike("clasificacion", "%CLIENTE%") \
            .lte("fecha", hace_3_dias + " 23:59") \
            .execute()
        leads = resultado.data or []
        print(f"📋 Leads para seguimiento: {len(leads)}")
        for lead in leads:
            email = lead.get("email", "").strip()
            if not email:
                continue
            # ✅ Plan: solo si incluye seguimiento automático y no está en solo lectura
            info_plan = get_plan_info(lead.get("vendedor"))
            if 'seguimiento_auto' not in info_plan['funciones'] or info_plan['solo_lectura']:
                continue
            enviado = enviar_seguimiento_automatico(
                cliente_id=lead.get("vendedor"),
                nombre=lead.get("nombre", ""),
                telefono=lead.get("telefono", ""),
                email_prospecto=email,
                zona=lead.get("zona_interes", ""),
                presupuesto=lead.get("presupuesto", "")
            )
            if enviado:
                supabase.table("leads").update({"seguimiento_enviado": True}) \
                    .eq("id", lead["id"]).execute()
                print(f"✅ Seguimiento enviado a {lead.get('nombre')} ({email})")
    except Exception as e:
        print(f"❌ Error en seguimiento automático: {e}")

def job_reporte_semanal():
    """
    Corre cada hora (vía cron externo). Revisa todos los clientes activos
    con país configurado, y le manda el reporte semanal solo a los que
    en este momento son las 8am del lunes en SU hora local — y que
    todavía no recibieron el reporte de esta semana. El email se envía
    en el idioma configurado para ese cliente.
    """
    print(f"🔄 [{datetime.now().strftime('%Y-%m-%d %H:%M')}] Revisando reportes semanales...")
    try:
        resultado = supabase.table("clientes").select("*").eq("activo", True).execute()
        clientes = resultado.data or []
        for cliente in clientes:
            # ✅ Plan: solo si incluye reporte semanal y no está en solo lectura
            info_plan = calcular_plan_info(cliente)
            if 'reporte_semanal' not in info_plan['funciones'] or info_plan['solo_lectura']:
                continue
            pais = cliente.get("pais", "")
            tz_name = PAISES_TIMEZONE.get(pais)
            if not tz_name:
                continue

            ahora_local = datetime.now(ZoneInfo(tz_name))

            # Solo lunes (weekday 0) a las 8am en su hora local
            if ahora_local.weekday() != 0 or ahora_local.hour != 8:
                continue

            semana_actual = f"{ahora_local.isocalendar()[0]}-W{ahora_local.isocalendar()[1]:02d}"
            if cliente.get("ultimo_reporte_semana") == semana_actual:
                continue  # Ya se le mandó esta semana

            resumen = generar_resumen_semanal(cliente["id"])
            if resumen is None:
                continue

            lang_cliente = get_idioma_default(cliente)
            enviado = enviar_reporte_semanal(cliente["id"], resumen, lang=lang_cliente)
            if enviado:
                supabase.table("clientes").update({
                    "ultimo_reporte_semana": semana_actual
                }).eq("id", cliente["id"]).execute()
                print(f"✅ Reporte semanal enviado a {cliente.get('nombre')} ({pais}, idioma={lang_cliente})")
    except Exception as e:
        print(f"❌ Error en job_reporte_semanal: {e}")

def job_recordatorios_visitas():
    """
    Corre cada 15-30 min (vía cron externo). Revisa visitas 'agendadas' y manda
    recordatorio al vendedor (siempre, como respaldo) y AL PROSPECTO directo
    (si el cliente tiene proveedor_email='google' y el lead tiene email) cuando
    faltan ~24h o ~3h para la visita (una sola vez cada uno, controlado por los
    flags recordatorio_24h_enviado/2h_enviado — este último ahora dispara a 3h).
    """
    print(f"🔄 [{datetime.now().strftime('%Y-%m-%d %H:%M')}] Revisando recordatorios de visitas...")
    try:
        _clientes_cache = {}
        resultado = supabase.table("visitas").select("*").eq("estado", "agendada").execute()
        visitas = resultado.data or []
        for visita in visitas:
            try:
                fecha_visita = datetime.fromisoformat(visita["fecha_visita"].replace("Z", "+00:00")).replace(tzinfo=None)
            except:
                continue
            # ✅ Hora local del cliente dueño de la visita (no la del servidor, que es UTC)
            if visita["vendedor"] not in _clientes_cache:
                _clientes_cache[visita["vendedor"]] = get_cliente(visita["vendedor"])
            cliente_visita = _clientes_cache[visita["vendedor"]]
            if not cliente_visita:
                continue
            ahora = ahora_local_cliente(cliente_visita)
            # ✅ Plan: recordatorios solo si incluye visitas y no está en solo lectura
            info_plan = calcular_plan_info(cliente_visita)
            if 'visitas' not in info_plan['funciones'] or info_plan['solo_lectura']:
                continue
            delta = fecha_visita - ahora
            if delta.total_seconds() <= 0:
                continue

            lead_r = supabase.table("leads").select("*").eq("id", visita["lead_id"]).execute()
            if not lead_r.data:
                continue
            lead = lead_r.data[0]
            lead_email = (lead.get("email") or "").strip()

            propiedad_titulo = None
            if visita.get("propiedad_id"):
                prop_r = supabase.table("propiedades").select("titulo").eq("id", visita["propiedad_id"]).execute()
                if prop_r.data:
                    propiedad_titulo = prop_r.data[0].get("titulo")

            cliente = get_cliente(visita["vendedor"])
            if not cliente:
                continue
            lang_cliente = get_idioma_default(cliente)
            fecha_str = fecha_visita.strftime("%d/%m/%Y %H:%M")

            if not visita.get("recordatorio_24h_enviado") and delta <= timedelta(hours=24):
                enviar_recordatorio_visita(
                    visita["vendedor"], lead.get("nombre", ""), lead.get("telefono", ""),
                    fecha_str, propiedad_titulo, "24h", lang=lang_cliente
                )
                if lead_email:
                    enviar_recordatorio_visita_prospecto(
                        visita["vendedor"], lead.get("nombre", ""), lead_email,
                        fecha_str, propiedad_titulo, "24h", lang=lang_cliente
                    )
                # ✅ Push al agente 24h antes — dirigido al asesor del lead si tiene uno.
                enviar_push_notification(
                    visita["vendedor"], lead.get("asesor_id"),
                    "📅 Visita en 24h",
                    f"{lead.get('nombre','')} — {fecha_str}" + (f" — {propiedad_titulo}" if propiedad_titulo else ""),
                    url_destino=f"/historial/{visita['vendedor']}"
                )
                supabase.table("visitas").update({"recordatorio_24h_enviado": True}).eq("id", visita["id"]).execute()
                print(f"✅ Recordatorio 24h enviado — visita {visita['id']}")

            if not visita.get("recordatorio_2h_enviado") and delta <= timedelta(hours=3):
                enviar_recordatorio_visita(
                    visita["vendedor"], lead.get("nombre", ""), lead.get("telefono", ""),
                    fecha_str, propiedad_titulo, "3h", lang=lang_cliente
                )
                if lead_email:
                    enviar_recordatorio_visita_prospecto(
                        visita["vendedor"], lead.get("nombre", ""), lead_email,
                        fecha_str, propiedad_titulo, "3h", lang=lang_cliente
                    )
                # ✅ Push al agente 3h antes.
                enviar_push_notification(
                    visita["vendedor"], lead.get("asesor_id"),
                    "📅 Visita en 3h",
                    f"{lead.get('nombre','')} — {fecha_str}" + (f" — {propiedad_titulo}" if propiedad_titulo else ""),
                    url_destino=f"/historial/{visita['vendedor']}"
                )
                supabase.table("visitas").update({"recordatorio_2h_enviado": True}).eq("id", visita["id"]).execute()
                print(f"✅ Recordatorio 3h enviado — visita {visita['id']}")
    except Exception as e:
        print(f"❌ Error en job_recordatorios_visitas: {e}")

@app.before_request
def verificar_sesion():
    rutas_publicas = ['formulario', 'formulario_asesor', 'index', 'seleccion_idioma_login',
                      'static', 'login', 'cambiar_idioma', 'cron_seguimiento', 'admin_login',
                      'inicio_formulario', 'chat_inmobiliario', 'inventario_publico',
                      'recuperar_password', 'reset_password', 'cron_reporte_semanal',
                      'test_reporte_semanal', 'cron_recordatorios_visitas',
                      'portal_prospecto', 'portal_confirmar_visita',
                      'privacidad', 'terminos']
    if request.endpoint in rutas_publicas:
        return
    if request.endpoint and request.endpoint.startswith('admin'):
        if not session.get('admin'):
            return redirect(url_for('admin_login'))
        admin_time = session.get('admin_time')
        if admin_time:
            if datetime.now() - datetime.fromisoformat(admin_time) > timedelta(minutes=30):
                # ✅ Antes session.clear() borraba también el csrf_token,
                # rompiendo cualquier formulario abierto en otra pestaña.
                session.pop('admin', None)
                session.pop('admin_time', None)
                return redirect(url_for('admin_login'))
            # ✅ Renovar el tiempo de actividad del admin en cada acción
            session['admin_time'] = datetime.now().isoformat()
        return
    if 'cliente' in session:
        login_time = session.get('login_time')
        if login_time:
            if datetime.now() - datetime.fromisoformat(login_time) > timedelta(minutes=30):
                cliente_id = session.get('cliente')
                # ✅ Mismo fix: solo borrar claves de login, no toda la sesión.
                for clave in ('cliente', 'login_time', 'asesor_id', 'asesor_nombre', 'asesor_rol'):
                    session.pop(clave, None)
                return redirect(url_for('login', cliente_id=cliente_id or 'roberto'))
            # ✅ Renovar el tiempo de actividad en cada acción (sesión por inactividad)
            session['login_time'] = datetime.now().isoformat()
        else:
            cliente_id = session.get('cliente')
            # ✅ Mismo fix aquí también.
            for clave in ('cliente', 'login_time', 'asesor_id', 'asesor_nombre', 'asesor_rol'):
                session.pop(clave, None)
            return redirect(url_for('login', cliente_id=cliente_id or 'roberto'))
    # ✅ PLANES — si el plan está vencido/cancelado, la cuenta queda en solo lectura
    # (se puede ver y exportar, pero no crear ni modificar). Los formularios
    # públicos de leads NO se bloquean, para no perder prospectos.
    if session.get('cliente') and request.method in ('POST', 'PUT', 'PATCH', 'DELETE') \
            and request.endpoint not in ENDPOINTS_SIEMPRE_PERMITIDOS:
        if get_plan_info(session.get('cliente'))['solo_lectura']:
            return _respuesta_bloqueo(session.get('cliente'), 'solo_lectura',
                                      request.endpoint in ENDPOINTS_JSON)

@app.after_request
def agregar_headers_seguridad(response):
    response.headers['X-Content-Type-Options'] = 'nosniff'
    response.headers['X-Frame-Options'] = 'DENY'
    response.headers['X-XSS-Protection'] = '1; mode=block'
    response.headers['Referrer-Policy'] = 'strict-origin-when-cross-origin'
    response.headers['Permissions-Policy'] = 'geolocation=(), microphone=(), camera=()'
    return response

def calcular_entropia_mensaje(texto):
    if not texto or len(texto) < 10: return 0
    palabras = texto.lower().split()
    unicas = set(palabras)
    return (len(unicas) / len(palabras)) if palabras else 0

# ============================================================
# ✅ PUNTUACIÓN DE LEADS (0-100) — explicable y sin adivinar
# Pesos: presupuesto 25 · plazo de compra 25 · forma de pago 20 ·
#        mensaje 15 · datos de contacto 10 · propósito 5
# ============================================================
PLAZOS_VALIDOS = {'m30': 25, '1_3m': 18, '3_6m': 8, 'despues': 2}
PAGOS_VALIDOS = {'contado': 20, 'credito_aprobado': 16, 'necesita_credito': 8, 'no_se': 3}
PROPOSITOS_VALIDOS = {'vivir': 5, 'invertir': 5, 'no_se': 1}

# Palabras completas (no pedazos de palabra: así "know" ya no activa "now").
_PALABRAS_INTENCION = {
    'comprar', 'compro', 'comprarla', 'comprarlo', 'invertir', 'inversion', 'inversión', 'contado',
    'visitar', 'visita', 'agendar', 'urgente', 'urgentemente', 'reservar', 'apartar', 'escriturar',
    'buy', 'purchase', 'invest', 'investment', 'cash', 'tour', 'visit', 'urgent', 'urgently', 'asap', 'reserve',
    'acheter', 'investir', 'comptant', 'visiter', 'urgent', 'rdv', 'réserver',
    'kaufen', 'investieren', 'besichtigen', 'besichtigung', 'dringend', 'sofort', 'termin',
    'investir',
}
_PALABRAS_CJK = ('购买', '購買', '买房', '買房', '投资', '投資', '现金', '現金', '紧急', '緊急', '预约', '預約', '看房')
_NEGACIONES = {'no', 'nunca', 'tampoco', 'sin', 'not', 'never', 'dont', "don't", 'cannot', 'pas', 'jamais',
               'nicht', 'kein', 'keine', 'nie', 'não', 'nao'}
_PALABRAS_PREMIUM = {'lujo', 'luxury', 'penthouse', 'roi', 'rentabilidad', 'yield', 'exclusive', 'exclusivo'}

def _presupuesto_a_numero(valor):
    try:
        limpio = re.sub(r'[^\d.]', '', str(valor or 0))
        if limpio.count('.') > 1:      # 1.500.000 (formato con puntos) -> 1500000
            limpio = limpio.replace('.', '')
        return float(limpio or 0)
    except Exception:
        return 0.0

def _intencion_en_mensaje(msg):
    """Cuenta señales reales de compra en el mensaje, ignorando las negadas ('no quiero comprar')."""
    texto = (msg or '').lower()
    tokens = re.findall(r"[\w']+", texto)
    encontradas = set()
    for i, tok in enumerate(tokens):
        if tok in _PALABRAS_INTENCION:
            previas = tokens[max(0, i - 3):i]
            if not any(n in _NEGACIONES for n in previas):
                encontradas.add(tok)
    for pal in _PALABRAS_CJK:
        pos = texto.find(pal)
        if pos != -1 and not (pos > 0 and texto[pos - 1] in '不没沒别'):
            encontradas.add(pal)
    return len(encontradas), tokens

def calcular_score_detallado(d):
    """Devuelve (puntaje 0-100, motivos) donde motivos es [{'k': clave, 'p': puntos}, ...]."""
    motivos = []
    def sumar(clave, pts):
        if pts > 0:
            motivos.append({"k": clave, "p": int(pts)})
        return int(pts)

    total = 0

    # Presupuesto (hasta 25)
    p_val = _presupuesto_a_numero(d.get("presupuesto", 0))
    if p_val >= 1000000: pts = 25
    elif p_val >= 500000: pts = 20
    elif p_val >= 250000: pts = 15
    elif p_val >= 150000: pts = 12
    elif p_val >= 50000: pts = 8
    elif p_val > 0: pts = 4
    else: pts = 0
    total += sumar("presupuesto", pts)

    # Plazo de compra (hasta 25) y forma de pago (hasta 20) — preguntas de un toque
    total += sumar("plazo", PLAZOS_VALIDOS.get(d.get("plazo_compra"), 0))
    total += sumar("pago", PAGOS_VALIDOS.get(d.get("forma_pago"), 0))

    # Mensaje (hasta 15): intención real + detalle
    msg = (d.get("mensaje") or "").strip()
    hits, tokens = _intencion_en_mensaje(msg)
    pts = 10 if hits >= 2 else (6 if hits == 1 else 0)
    if len(tokens) >= 12:
        pts += 3
    if any(t in _PALABRAS_PREMIUM for t in tokens):
        pts += 2
    total += sumar("mensaje", min(pts, 15))

    # Datos de contacto (hasta 10)
    pts = 0
    if len((d.get("nombre") or "").split()) >= 2: pts += 3
    if (d.get("email") or "").strip(): pts += 4
    if len(re.sub(r'\D', '', d.get("telefono") or "")) >= 8: pts += 3
    total += sumar("datos", pts)

    # Propósito (hasta 5)
    total += sumar("proposito", PROPOSITOS_VALIDOS.get(d.get("proposito"), 0))

    return min(int(total), 100), motivos

def motor_scoring_global(d):
    return calcular_score_detallado(d)[0]

def calificar_lead_profesional(score):
    if score >= 80: return "💎 VIP / INVERSIONISTA", "MUY_CALIENTE"
    elif score >= 60: return "🔥 PROSPECTO A", "CALIENTE"
    elif score >= 35: return "🟡 SEGUIMIENTO B", "MEDIO"
    return "❄️ LEAD FRIO", "FRIO"

def obtener_leads_por_periodo(cliente_id, periodo="todo"):
    try:
        resultado = supabase.table("leads").select("*").eq("vendedor", cliente_id).execute()
        leads = resultado.data
        if not leads: return []
        hoy = datetime.now()
        if periodo == "semana": fecha_limite = hoy - timedelta(days=7)
        elif periodo == "mes": fecha_limite = hoy - timedelta(days=30)
        elif periodo == "año": fecha_limite = hoy - timedelta(days=365)
        else: fecha_limite = datetime(2000, 1, 1)
        leads_filtrados = []
        for lead in leads:
            fecha_str = lead.get("fecha", "")
            if fecha_str:
                try:
                    fecha = datetime.strptime(fecha_str.split(" ")[0], "%Y-%m-%d")
                    if fecha >= fecha_limite:
                        leads_filtrados.append(lead)
                except:
                    leads_filtrados.append(lead)
        return leads_filtrados if leads_filtrados else leads
    except Exception as e:
        print(f"Error obteniendo leads: {e}")
        return []

def generar_pdf_leads(cliente_id, periodo="todo", cliente_nombre="", textos=None):
    if textos is None: textos = {}
    try:
        leads = obtener_leads_por_periodo(cliente_id, periodo)
        pdf_buffer = BytesIO()
        doc = SimpleDocTemplate(pdf_buffer, pagesize=letter, topMargin=0.5*inch, bottomMargin=0.5*inch)
        elements = []
        styles = getSampleStyleSheet()
        title_style = ParagraphStyle('CustomTitle', parent=styles['Heading1'], fontSize=16,
            textColor=colors.HexColor('#667eea'), spaceAfter=6, alignment=1)
        subtitle_style = ParagraphStyle('CustomSubtitle', parent=styles['Normal'], fontSize=9,
            textColor=colors.HexColor('#666666'), spaceAfter=20, alignment=1)
        titulo_pdf = textos.get('pdf_reporte', 'REPORTE DE LEADS')
        periodo_label = textos.get('pdf_periodo', 'Período')
        fecha_label = textos.get('pdf_fecha', 'Fecha')
        elements.append(Paragraph(f"{titulo_pdf} - {cliente_nombre}", title_style))
        elements.append(Paragraph(f"{periodo_label}: {periodo.upper()} | {fecha_label}: {datetime.now().strftime('%d/%m/%Y %H:%M')}", subtitle_style))
        elements.append(Spacer(1, 0.15*inch))
        col_fecha = textos.get('pdf_col_fecha', 'Fecha')
        col_nombre = textos.get('pdf_col_nombre', 'Nombre')
        col_telefono = textos.get('pdf_col_telefono', 'Telefono')
        col_zona = textos.get('pdf_col_zona', 'Zona')
        col_presupuesto = textos.get('pdf_col_presupuesto', 'Presupuesto')
        col_clasificacion = textos.get('pdf_col_clasificacion', 'Clasificacion')
        col_score = textos.get('pdf_col_score', 'Score')
        col_temperatura = textos.get('pdf_col_temperatura', 'Temperatura')
        data = [[col_fecha, col_nombre, col_telefono, col_zona, col_presupuesto, col_clasificacion, col_score, col_temperatura]]
        for lead in leads:
            data.append([
                str(lead.get("fecha", ""))[:10], str(lead.get("nombre", ""))[:18],
                str(lead.get("telefono", ""))[:12], str(lead.get("zona_interes", ""))[:10],
                str(lead.get("presupuesto", 0))[:12], str(lead.get("clasificacion", ""))[:12],
                str(lead.get("score", 0)), str(lead.get("temperatura", ""))[:10]
            ])
        table = Table(data, colWidths=[0.85*inch, 1.1*inch, 0.95*inch, 0.85*inch, 1.1*inch, 1.15*inch, 0.55*inch, 0.9*inch])
        table.setStyle(TableStyle([
            ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#667eea')),
            ('TEXTCOLOR', (0, 0), (-1, 0), colors.whitesmoke),
            ('ALIGN', (0, 0), (-1, -1), 'CENTER'),
            ('ALIGN', (1, 1), (1, -1), 'LEFT'),
            ('FONTNAME', (0, 0), (-1, 0), 'Helvetica-Bold'),
            ('FONTSIZE', (0, 0), (-1, 0), 9),
            ('BOTTOMPADDING', (0, 0), (-1, 0), 10),
            ('BACKGROUND', (0, 1), (-1, -1), colors.white),
            ('GRID', (0, 0), (-1, -1), 1, colors.HexColor('#cccccc')),
            ('FONTNAME', (0, 1), (-1, -1), 'Helvetica'),
            ('FONTSIZE', (0, 1), (-1, -1), 8),
            ('ROWBACKGROUNDS', (0, 1), (-1, -1), [colors.white, colors.HexColor('#f9f9f9')]),
            ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
            ('TOPPADDING', (0, 1), (-1, -1), 6),
            ('BOTTOMPADDING', (0, 1), (-1, -1), 6),
        ]))
        elements.append(table)
        doc.build(elements)
        pdf_buffer.seek(0)
        return pdf_buffer
    except Exception as e:
        print(f"Error generando PDF: {str(e)}")
        return None

# ============================================================
# PANEL DE ADMIN
# ============================================================

@app.route("/admin/login", methods=["GET", "POST"])
@limiter.limit("5 per minute", methods=["POST"])
def admin_login():
    error = None
    if request.method == "POST":
        # ✅ Antes pedía "Recarga la página" — ahora se regenera el token
        # solo, sin que el usuario tenga que hacerlo a mano.
        if not csrf_valido():
            session.pop('csrf_token', None)
            error = "Tu sesión de formulario expiró. Intenta de nuevo."
            return render_template("admin_login.html", error=error)
        password = request.form.get("password", "")
        admin_pass = os.environ.get("ADMIN_PASSWORD")
        if not admin_pass:
            log_accion('ADMIN_LOGIN_MISCONFIG', 'ADMIN_PASSWORD no configurada', get_remote_address())
            error = "Configuración de administrador incompleta. Contacta al desarrollador."
            return render_template("admin_login.html", error=error)
        if secrets.compare_digest(password, admin_pass):
            session["admin"] = True
            session["admin_time"] = datetime.now().isoformat()
            log_accion('ADMIN_LOGIN', 'Login exitoso', get_remote_address())
            return redirect(url_for('admin_panel'))
        log_accion('ADMIN_LOGIN_FAIL', 'Contraseña incorrecta', get_remote_address())
        error = "Contraseña incorrecta"
    return render_template("admin_login.html", error=error)

@app.route("/admin/logout")
def admin_logout():
    log_accion('ADMIN_LOGOUT', '', get_remote_address())
    session.pop("admin", None)
    session.pop("admin_time", None)
    return redirect(url_for('admin_login'))

@app.route("/admin")
def admin_panel():
    if not session.get("admin"):
        return redirect(url_for('admin_login'))
    try:
        resultado = supabase.table("clientes").select("*").order("created_at", desc=True).execute()
        clientes = resultado.data or []
        for c in clientes:
            try:
                leads_r = supabase.table("leads").select("id", count="exact").eq("vendedor", c['id']).execute()
                c['total_leads'] = leads_r.count or 0
            except:
                c['total_leads'] = 0
    except Exception as e:
        clientes = []
        print(f"Error cargando panel admin: {e}")
    return render_template("admin.html", clientes=clientes)

@app.route("/admin/ip-debug")
def admin_ip_debug():
    """Diagnóstico temporal (solo admin): muestra qué IP ve la app. Se puede borrar después."""
    if not session.get("admin"):
        return redirect(url_for('admin_login'))
    h = request.headers
    return (
        "<pre style='font-family:monospace;padding:24px;font-size:15px'>"
        f"IP que usa la app: {get_remote_address()}\n"
        f"remote_addr:       {request.remote_addr}\n"
        f"X-Forwarded-For:   {h.get('X-Forwarded-For', '-')}\n"
        f"CF-Connecting-IP:  {h.get('CF-Connecting-IP', '-')}\n"
        f"True-Client-IP:    {h.get('True-Client-IP', '-')}\n"
        "</pre>"
    )

def _aviso_admin(titulo, mensaje):
    """Pantalla simple de aviso para el admin, con enlace para volver al panel."""
    return f"""<!doctype html><html lang="es"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>IPOX</title></head>
<body style="margin:0;background:#F6F4EF;font-family:system-ui,sans-serif;color:#0B1F3A;">
<div style="max-width:480px;margin:12vh auto;padding:32px;background:#fff;border-top:4px solid #C9A24B;border-radius:12px;box-shadow:0 4px 20px rgba(11,31,58,.08);">
<h2 style="font-family:Georgia,'Times New Roman',serif;margin:0 0 12px;">{titulo}</h2>
<p style="line-height:1.5;margin:0 0 24px;">{mensaje}</p>
<a href="{url_for('admin_panel')}" style="display:inline-block;background:#0B1F3A;color:#fff;padding:12px 22px;border-radius:999px;text-decoration:none;">← Volver al panel</a>
</div></body></html>""", 400

@app.route("/admin/cliente/nuevo", methods=["POST"])
def admin_nuevo_cliente():
    if not session.get("admin"):
        return redirect(url_for('admin_panel'))
    verificar_csrf()
    try:
        cliente_id = request.form.get("id", "").strip().lower().replace(" ", "_")
        if not cliente_id:
            return redirect(url_for('admin_panel'))
        # ✅ Validación de inputs — el id de cliente se usa en URLs, así que
        # limitamos su formato; y validamos el email si viene con contenido.
        if not cliente_id_valido(cliente_id):
            print(f"⚠️ admin_nuevo_cliente: id inválido rechazado: {cliente_id}")
            return _aviso_admin("ID no válido", "Usa solo letras minúsculas, números, guion y guion bajo (de 3 a 50 caracteres). Ejemplo: juan-realty")
        ya_existe = supabase.table("clientes").select("id").eq("id", cliente_id).execute()
        if ya_existe.data:
            return _aviso_admin("Ese ID ya está en uso", f"Ya existe un cliente con el ID «{cliente_id}». Prueba con otro, por ejemplo agregando la empresa o la ciudad: {cliente_id}-propiedades.")
        email_vendedor = request.form.get("email_vendedor", "").strip()
        if not email_valido(email_vendedor):
            print(f"⚠️ admin_nuevo_cliente: email inválido rechazado: {email_vendedor}")
            return redirect(url_for('admin_panel'))
        password_raw = request.form.get("password", "").strip()
        password_hash = generate_password_hash(password_raw) if password_raw else generate_password_hash(secrets.token_hex(16))
        data = {
            "id": cliente_id,
            "nombre": request.form.get("nombre", "").strip()[:150],
            "email_vendedor": email_vendedor[:150],
            "whatsapp": request.form.get("whatsapp", "").strip()[:30],
            "usuario": request.form.get("usuario", "").strip()[:80],
            "password": password_hash,
            "idioma_default": request.form.get("idioma_default", "español"),
            "pais": request.form.get("pais", "").strip()[:100],
            "color_primario": request.form.get("color_primario", "#667eea"),
            "premium_email": True,
            "email_api_key": request.form.get("email_api_key", "").strip(),
            "activo": True
        }
        supabase.table("clientes").insert(data).execute()
        log_accion('ADMIN_NUEVO_CLIENTE', f"id={cliente_id}", get_remote_address())
    except Exception as e:
        print(f"❌ Error creando cliente: {e}")
    return redirect(url_for('admin_panel'))

@app.route("/admin/cliente/editar/<cliente_id>", methods=["POST"])
def admin_editar_cliente(cliente_id):
    if not session.get("admin"):
        return redirect(url_for('admin_panel'))
    verificar_csrf()
    try:
        email_vendedor = request.form.get("email_vendedor", "").strip()
        if not email_valido(email_vendedor):
            print(f"⚠️ admin_editar_cliente: email inválido rechazado: {email_vendedor}")
            return redirect(url_for('admin_panel'))
        data = {
            "nombre": request.form.get("nombre", "").strip()[:150],
            "email_vendedor": email_vendedor[:150],
            "whatsapp": request.form.get("whatsapp", "").strip()[:30],
            "usuario": request.form.get("usuario", "").strip()[:80],
            "idioma_default": request.form.get("idioma_default", "español"),
            "pais": request.form.get("pais", "").strip()[:100],
            "color_primario": request.form.get("color_primario", "#667eea"),
            "email_api_key": request.form.get("email_api_key", "").strip(),
            "activo": request.form.get("activo") == "on"
        }
        nueva_password = request.form.get("password", "").strip()
        if nueva_password:
            data["password"] = generate_password_hash(nueva_password)
        supabase.table("clientes").update(data).eq("id", cliente_id).execute()
        log_accion('ADMIN_EDITAR_CLIENTE', f"id={cliente_id}", get_remote_address())
    except Exception as e:
        print(f"❌ Error editando cliente: {e}")
    return redirect(url_for('admin_panel'))

@app.route("/admin/cliente/email-config/<cliente_id>", methods=["POST"])
def admin_config_email(cliente_id):
    if not session.get("admin"):
        return redirect(url_for('admin_panel'))
    verificar_csrf()
    try:
        proveedor = request.form.get("proveedor_email", "ninguno").strip()
        data = {"proveedor_email": proveedor}

        if proveedor == "google":
            gmail_email = request.form.get("gmail_email", "").strip()
            gmail_password = request.form.get("gmail_app_password", "").strip()
            if gmail_email:
                if not email_valido(gmail_email):
                    print(f"⚠️ admin_config_email: gmail_email inválido rechazado: {gmail_email}")
                    return redirect(url_for('admin_panel'))
                data["gmail_email"] = gmail_email
            if gmail_password:
                data["gmail_app_password_cifrada"] = cifrar_texto(gmail_password)

        supabase.table("clientes").update(data).eq("id", cliente_id).execute()
        log_accion('ADMIN_CONFIG_EMAIL', f"id={cliente_id} proveedor={proveedor}", get_remote_address())
    except Exception as e:
        print(f"❌ Error configurando email: {e}")
    return redirect(url_for('admin_panel'))

@app.route("/admin/cliente/toggle/<cliente_id>", methods=["POST"])
def admin_toggle_cliente(cliente_id):
    if not session.get("admin"):
        return redirect(url_for('admin_panel'))
    verificar_csrf()
    try:
        nuevo_estado = request.form.get("nuevo_estado", "false") == "true"
        supabase.table("clientes").update({"activo": nuevo_estado}).eq("id", cliente_id).execute()
    except Exception as e:
        print(f"❌ Error: {e}")
    return redirect(url_for('admin_panel'))

@app.route("/admin/cliente/borrar/<cliente_id>", methods=["POST"])
def admin_borrar_cliente(cliente_id):
    if not session.get("admin"):
        return redirect(url_for('admin_panel'))
    verificar_csrf()
    try:
        supabase.table("leads").delete().eq("vendedor", cliente_id).execute()
        supabase.table("propiedades").delete().eq("vendedor", cliente_id).execute()
        supabase.table("asesores").delete().eq("cliente_id", cliente_id).execute()
        supabase.table("clientes").delete().eq("id", cliente_id).execute()
        log_accion('ADMIN_BORRAR_CLIENTE', f"id={cliente_id}", get_remote_address())
    except Exception as e:
        print(f"❌ Error eliminando cliente: {e}")
    return redirect(url_for('admin_panel'))

# ============================================================
# ✅ PLANES — página del cliente y administración de planes/pagos
# ============================================================
CONTACTO_VENTAS_WHATSAPP = os.environ.get("CONTACTO_VENTAS_WHATSAPP", "")
CONTACTO_VENTAS_EMAIL = os.environ.get("CONTACTO_VENTAS_EMAIL", "")
_TIPOS_PAGO = ('mensualidad', 'anual', 'instalacion', 'extra')
_MONEDA_REGEX = re.compile(r'^[A-Z]{3}$')

def _fecha_a_timestamp(fecha_txt):
    """'2026-11-30' -> '2026-11-30T23:59:59+00:00' (fin de ese día, UTC), o None."""
    fecha_txt = (fecha_txt or "").strip()
    if not fecha_txt:
        return None
    try:
        d = datetime.strptime(fecha_txt, "%Y-%m-%d")
    except ValueError:
        return None
    return d.replace(hour=23, minute=59, second=59, tzinfo=timezone.utc).isoformat()

_OFERTA_CACHE = {'t': 0, 'v': None}

def get_oferta():
    """Oferta de lanzamiento vigente (caché de 30 s). Si falla, queda apagada."""
    ahora = time.time()
    if _OFERTA_CACHE['v'] is not None and ahora - _OFERTA_CACHE['t'] < 30:
        return _OFERTA_CACHE['v']
    valor = {}
    try:
        r = supabase.table("configuracion").select("valor").eq("clave", OFERTA_CLAVE).execute()
        if r.data:
            valor = r.data[0].get("valor") or {}
    except Exception as e:
        print(f"⚠️ No se pudo leer la oferta de lanzamiento: {e}")
    oferta = normalizar_oferta(valor)
    _OFERTA_CACHE.update({'t': ahora, 'v': oferta})
    return oferta

def guardar_oferta(oferta):
    """Guarda la oferta (actualiza si ya existe, si no la crea)."""
    fila = {"valor": oferta, "updated_at": datetime.now(timezone.utc).isoformat()}
    r = supabase.table("configuracion").update(fila).eq("clave", OFERTA_CLAVE).execute()
    if not r.data:
        supabase.table("configuracion").insert({"clave": OFERTA_CLAVE, **fila}).execute()
    _OFERTA_CACHE['v'] = None

@app.route("/mi-plan/<cliente_id>")
def mi_plan(cliente_id):
    id_clean = cliente_id.lower()
    if session.get("cliente") != id_clean:
        return redirect(url_for('login', cliente_id=id_clean))
    # La facturación es solo del dueño de la inmobiliaria
    if not es_dueno():
        return redirect(url_for('historial', cliente_id=id_clean))
    vendedor = get_cliente(id_clean)
    if not vendedor:
        return "Error 404", 404
    info = calcular_plan_info(vendedor)
    uso = {
        'asesores': contar_asesores_activos(id_clean),
        'propiedades': contar_propiedades(id_clean),
    }
    try:
        pagos_r = supabase.table("pagos").select("*").eq("cliente_id", id_clean) \
            .order("created_at", desc=True).limit(12).execute()
        pagos = pagos_r.data or []
    except Exception:
        pagos = []
    precio = calcular_precio_cliente(vendedor)
    bloqueado = request.args.get('bloqueado', '').strip()[:40]
    mensaje = mensaje_bloqueo(bloqueado, session.get('idioma', 'es')) if bloqueado else ''
    return render_template("mi_plan.html",
                           cliente=vendedor, cliente_id=id_clean, info=info, uso=uso,
                           pagos=pagos, planes=PLANES, orden_planes=ORDEN_PLANES,
                           funciones=FUNCIONES, mensaje_bloqueo=mensaje, precio=precio,
                           contacto_wa=limpiar_telefono(CONTACTO_VENTAS_WHATSAPP),
                           contacto_email=CONTACTO_VENTAS_EMAIL)

@app.route("/admin/planes")
def admin_planes():
    if not session.get("admin"):
        return redirect(url_for('admin_login'))
    aviso = session.pop('aviso_planes', '')
    try:
        res = supabase.table("clientes").select("*").order("created_at", desc=True).execute()
        clientes = res.data or []
    except Exception as e:
        print(f"❌ Error cargando clientes en admin_planes: {e}")
        clientes = []
    filas = []
    nombres = {}
    for c in clientes:
        nombres[c['id']] = c.get('nombre', c['id'])
        filas.append({
            'c': c,
            'info': calcular_plan_info(c),
            'uso_asesores': contar_asesores_activos(c['id']),
            'uso_propiedades': contar_propiedades(c['id']),
            'precio': calcular_precio_cliente(c),
            'region': region_precio(c.get('pais')),
            'descuento_pct': int(c.get('descuento_pct') or 0),
            'instalacion_gratis': bool(c.get('instalacion_gratis')),
        })

    # Resumen general
    kpis = {
        'total': len(filas),
        'pagando': sum(1 for f in filas if f['info']['plan'] != 'fundador'
                       and f['info']['estado_efectivo'] in ('activo', 'gracia')),
        'fundadores': sum(1 for f in filas if f['info']['plan'] == 'fundador'),
        'pruebas': sum(1 for f in filas if f['info']['estado_efectivo'] == 'prueba'),
        'problemas': sum(1 for f in filas if f['info']['estado_efectivo'] in ('gracia', 'vencido', 'cancelado')),
    }

    # Clientes que requieren atención (vencidos, pago pendiente, pruebas o planes por vencer)
    atencion = []
    for f in filas:
        info, c = f['info'], f['c']
        ef, d = info['estado_efectivo'], info['dias_restantes']
        base = {'id': c['id'], 'nombre': c.get('nombre') or c['id']}
        if ef == 'vencido':
            atencion.append({**base, 'nivel': 'bad', 'texto': 'Plan vencido: la cuenta está en solo lectura'})
        elif ef == 'cancelado':
            atencion.append({**base, 'nivel': 'bad', 'texto': 'Plan cancelado: la cuenta está en solo lectura'})
        elif ef == 'gracia':
            atencion.append({**base, 'nivel': 'warn', 'texto': 'Pago pendiente: está en los días de gracia'})
        elif ef == 'prueba' and d is not None and d <= 3:
            atencion.append({**base, 'nivel': 'info', 'texto': f'La prueba termina en {max(d, 0)} día(s)'})
        elif ef == 'activo' and d is not None and 0 <= d <= 7:
            atencion.append({**base, 'nivel': 'info', 'texto': f'El plan vence en {d} día(s)'})

    # Pagos registrados este mes (por moneda) y últimos pagos
    mes = datetime.now(timezone.utc).strftime("%Y-%m")
    ingresos = {}
    try:
        r = supabase.table("pagos").select("monto,moneda").gte("created_at", f"{mes}-01").execute()
        for p in r.data or []:
            ingresos[p.get('moneda') or 'USD'] = ingresos.get(p.get('moneda') or 'USD', 0) + float(p.get('monto') or 0)
    except Exception:
        pass
    ingresos_txt = " · ".join(f"{v:,.2f} {k}" for k, v in ingresos.items()) or "0.00"
    try:
        pagos_r = supabase.table("pagos").select("*").order("created_at", desc=True).limit(25).execute()
        pagos = pagos_r.data or []
    except Exception:
        pagos = []
    return render_template("admin_planes.html",
                           filas=filas, planes=PLANES, orden_planes=['fundador'] + ORDEN_PLANES,
                           estados=ESTADOS_PLAN, estado_textos=ESTADO_TEXTOS, funciones=FUNCIONES,
                           pagos=pagos, nombres=nombres, tipos_pago=_TIPOS_PAGO,
                           oferta=get_oferta(), precios=PRECIOS_USD, asesor_extra=ASESOR_EXTRA_USD,
                           instalacion=INSTALACION_USD, meses_gratis=MESES_GRATIS_ANUAL,
                           dias_prueba=DIAS_PRUEBA, kpis=kpis, atencion=atencion,
                           ingresos_txt=ingresos_txt, aviso=aviso)

@app.route("/admin/planes/guardar/<cliente_id>", methods=["POST"])
def admin_plan_guardar(cliente_id):
    if not session.get("admin"):
        return redirect(url_for('admin_login'))
    verificar_csrf()
    try:
        plan = request.form.get("plan", "fundador")
        estado = request.form.get("plan_estado", "activo")
        if plan not in PLANES or estado not in ESTADOS_PLAN:
            session['aviso_planes'] = "❌ Plan o estado no válido."
            return redirect(url_for('admin_planes'))
        extras = {
            "asesores": max(0, int(request.form.get("extra_asesores", 0) or 0)),
            "propiedades": max(0, int(request.form.get("extra_propiedades", 0) or 0)),
            "funciones": [f for f in request.form.getlist("funciones_extra") if f in FUNCIONES],
        }
        descuento = max(0, min(100, int(request.form.get("descuento_pct", 0) or 0)))
        supabase.table("clientes").update({
            "plan": plan,
            "plan_estado": estado,
            "plan_vence": _fecha_a_timestamp(request.form.get("plan_vence", "")),
            "limites_extra": extras,
            "descuento_pct": descuento,
            "instalacion_gratis": request.form.get("instalacion_gratis") == "on",
        }).eq("id", cliente_id).execute()
        invalidar_plan_cache(cliente_id)
        session['aviso_planes'] = f"✅ Plan guardado: {PLANES[plan]['nombre']} ({ESTADO_TEXTOS[estado]})."
        log_accion('ADMIN_PLAN_GUARDADO', f"id={cliente_id} plan={plan} estado={estado}", get_remote_address())
    except Exception as e:
        session['aviso_planes'] = "❌ No se pudo guardar el plan. Revisa los datos."
        print(f"❌ Error guardando plan: {e}")
    return redirect(url_for('admin_planes'))

@app.route("/admin/planes/oferta", methods=["POST"])
def admin_oferta_guardar():
    """Enciende/apaga la oferta de lanzamiento y define su descuento. Sin fecha de fin."""
    if not session.get("admin"):
        return redirect(url_for('admin_login'))
    verificar_csrf()
    try:
        descuento = int(request.form.get("descuento_pct", 0) or 0)   # si no es número, cae al aviso de error
        oferta = normalizar_oferta({
            "activa": request.form.get("activa") == "on",
            "descuento_pct": descuento,
            "instalacion_gratis": request.form.get("instalacion_gratis") == "on",
        })
        guardar_oferta(oferta)
        estado = "ACTIVA" if oferta["activa"] else "apagada"
        session['aviso_planes'] = f"✅ Oferta de lanzamiento {estado} ({oferta['descuento_pct']}% de descuento)."
        log_accion('ADMIN_OFERTA_GUARDADA', f"activa={oferta['activa']} pct={oferta['descuento_pct']} inst={oferta['instalacion_gratis']}", get_remote_address())
    except Exception as e:
        session['aviso_planes'] = "❌ No se pudo guardar la oferta."
        print(f"❌ Error guardando oferta: {e}")
    return redirect(url_for('admin_planes'))

@app.route("/admin/planes/prueba/<cliente_id>", methods=["POST"])
def admin_plan_prueba(cliente_id):
    """Inicia una prueba gratis (DIAS_PRUEBA días) para ese cliente."""
    if not session.get("admin"):
        return redirect(url_for('admin_login'))
    verificar_csrf()
    try:
        plan = request.form.get("plan", "profesional")
        if plan not in PLANES:
            plan = "profesional"
        hasta = (datetime.now(timezone.utc) + timedelta(days=DIAS_PRUEBA)).strftime("%Y-%m-%d")
        supabase.table("clientes").update({
            "plan": plan,
            "plan_estado": "prueba",
            "plan_vence": _fecha_a_timestamp(hasta),
        }).eq("id", cliente_id).execute()
        invalidar_plan_cache(cliente_id)
        session['aviso_planes'] = f"✅ Prueba de {DIAS_PRUEBA} días iniciada (hasta {hasta})."
        log_accion('ADMIN_PRUEBA_INICIADA', f"id={cliente_id} plan={plan}", get_remote_address())
    except Exception as e:
        session['aviso_planes'] = "❌ No se pudo iniciar la prueba."
        print(f"❌ Error iniciando prueba: {e}")
    return redirect(url_for('admin_planes'))

@app.route("/admin/planes/pago/<cliente_id>", methods=["POST"])
def admin_pago_registrar(cliente_id):
    """Registra un pago hecho a mano (transferencia, PayPal, etc.) y, si se
    marca, extiende el plan hasta la fecha indicada."""
    if not session.get("admin"):
        return redirect(url_for('admin_login'))
    verificar_csrf()
    try:
        tipo = request.form.get("tipo", "mensualidad")
        if tipo not in _TIPOS_PAGO:
            session['aviso_planes'] = "❌ Tipo de pago no válido."
            return redirect(url_for('admin_planes'))
        monto = max(0.0, float(request.form.get("monto", 0) or 0))
        moneda = (request.form.get("moneda", "USD") or "USD").strip().upper()
        if not _MONEDA_REGEX.match(moneda):
            moneda = "USD"
        desde_txt = (request.form.get("periodo_desde", "") or "").strip()
        hasta_txt = (request.form.get("periodo_hasta", "") or "").strip()
        pago = {
            "cliente_id": cliente_id,
            "tipo": tipo,
            "monto": monto,
            "moneda": moneda,
            "metodo": request.form.get("metodo", "").strip()[:40],
            "referencia": request.form.get("referencia", "").strip()[:80],
            "periodo_desde": desde_txt or datetime.now(timezone.utc).strftime("%Y-%m-%d"),
            "periodo_hasta": hasta_txt or None,
            "notas": request.form.get("notas", "").strip()[:300],
        }
        supabase.table("pagos").insert(pago).execute()

        cambios = {}
        plan_nuevo = request.form.get("plan", "").strip()
        if plan_nuevo in PLANES:
            cambios["plan"] = plan_nuevo
        if request.form.get("extender") == "on" and tipo in ('mensualidad', 'anual') and hasta_txt:
            venc = _fecha_a_timestamp(hasta_txt)
            if venc:
                cambios["plan_vence"] = venc
                cambios["plan_estado"] = "activo"
        if cambios:
            supabase.table("clientes").update(cambios).eq("id", cliente_id).execute()
        invalidar_plan_cache(cliente_id)
        extendido = " Plan extendido." if "plan_vence" in cambios else ""
        session['aviso_planes'] = f"✅ Pago registrado: {monto:,.2f} {moneda}.{extendido}"
        log_accion('ADMIN_PAGO_REGISTRADO', f"id={cliente_id} tipo={tipo} monto={monto} {moneda}", get_remote_address())
    except Exception as e:
        session['aviso_planes'] = "❌ No se pudo registrar el pago. Revisa los datos."
        print(f"❌ Error registrando pago: {e}")
    return redirect(url_for('admin_planes'))

# ============================================================
# GESTIÓN DE ASESORES
# ============================================================

@app.route("/asesores/<cliente_id>/nuevo", methods=["POST"])
def crear_asesor(cliente_id):
    id_clean = cliente_id.lower()
    if session.get("cliente") != id_clean or not es_dueno():
        return "No autorizado", 403
    verificar_csrf()
    nombre = request.form.get("nombre", "").strip()
    usuario = request.form.get("usuario", "").strip()
    password_raw = request.form.get("password", "").strip()
    # ✅ El rol solo puede ser 'asesor' o 'gerente' — cualquier otro valor
    # (o ausente) cae a 'asesor' por seguridad.
    rol = request.form.get("rol", "asesor").strip()
    if rol not in ('asesor', 'gerente'):
        rol = 'asesor'
    # ✅ Plan: rol de gerente y límite de asesores
    if rol == 'gerente':
        bloqueo = bloqueo_funcion(id_clean, 'rol_gerente')
        if bloqueo:
            return bloqueo
    bloqueo = bloqueo_limite(id_clean, 'asesores')
    if bloqueo:
        return bloqueo
    # ✅ Validación server-side — el HTML ya marca estos campos "required",
    # pero eso no protege si alguien manda el POST directo sin pasar por el form.
    if not nombre or not usuario or not password_raw:
        return redirect(url_for('historial', cliente_id=id_clean, asesor_error='campos_requeridos'))
    email_asesor = request.form.get("email", "").strip()
    if not email_valido(email_asesor):
        return redirect(url_for('historial', cliente_id=id_clean, asesor_error='campos_requeridos'))
    try:
        data = {
            "cliente_id": id_clean,
            "nombre": nombre[:150],
            "usuario": usuario[:80],
            "password": generate_password_hash(password_raw),
            "email": email_asesor[:150],
            "rol": rol,
            "activo": True
        }
        supabase.table("asesores").insert(data).execute()
        log_accion('CREAR_ASESOR', f"cliente={id_clean}", get_remote_address(), id_clean)
    except Exception as e:
        print(f"❌ Error creando asesor: {e}")
        # ✅ Antes este error se tragaba en silencio y el modal no decía nada.
        # Si es un usuario duplicado (dentro del mismo cliente), se lo avisamos
        # al usuario en vez de dejarlo adivinando por qué no se creó.
        if 'duplicate key' in str(e) and 'usuario' in str(e):
            return redirect(url_for('historial', cliente_id=id_clean, asesor_error='usuario_duplicado'))
        return redirect(url_for('historial', cliente_id=id_clean, asesor_error='error_generico'))
    return redirect(url_for('historial', cliente_id=id_clean))

@app.route("/asesores/<cliente_id>/toggle/<int:asesor_id>", methods=["POST"])
def toggle_asesor(cliente_id, asesor_id):
    id_clean = cliente_id.lower()
    if session.get("cliente") != id_clean or not es_dueno():
        return "No autorizado", 403
    verificar_csrf()
    try:
        nuevo_estado = request.form.get("nuevo_estado", "false") == "true"
        supabase.table("asesores").update({"activo": nuevo_estado}) \
            .eq("id", asesor_id).eq("cliente_id", id_clean).execute()
    except Exception as e:
        print(f"❌ Error toggling asesor: {e}")
    return redirect(url_for('historial', cliente_id=id_clean))

@app.route("/asesores/<cliente_id>/borrar/<int:asesor_id>", methods=["POST"])
def borrar_asesor(cliente_id, asesor_id):
    id_clean = cliente_id.lower()
    if session.get("cliente") != id_clean or not es_dueno():
        return "No autorizado", 403
    verificar_csrf()
    try:
        # ✅ Se verifica que el asesor pertenezca a este cliente ANTES de tocar
        # nada — antes se desasignaban leads (update sobre "leads") sin haber
        # confirmado que el asesor_id fuera de este cliente, lo que permitía
        # afectar leads de otra inmobiliaria pasando un asesor_id ajeno.
        asesor_check = supabase.table("asesores").select("id").eq("id", asesor_id).eq("cliente_id", id_clean).execute()
        if not asesor_check.data:
            return "Asesor no encontrado", 404
        supabase.table("leads").update({"asesor_id": None}).eq("asesor_id", asesor_id).eq("vendedor", id_clean).execute()
        supabase.table("asesores").delete().eq("id", asesor_id).eq("cliente_id", id_clean).execute()
    except Exception as e:
        print(f"❌ Error eliminando asesor: {e}")
    return redirect(url_for('historial', cliente_id=id_clean))

@app.route("/asesores/<cliente_id>/detalle/<int:asesor_id>")
def detalle_asesor(cliente_id, asesor_id):
    id_clean = cliente_id.lower()
    if session.get("cliente") != id_clean or not es_dueno():
        return redirect(url_for('login', cliente_id=id_clean))
    vendedor = get_cliente(id_clean)
    if not vendedor: return "Error 404", 404
    try:
        asesor_r = supabase.table("asesores").select("*").eq("id", asesor_id).eq("cliente_id", id_clean).execute()
        if not asesor_r.data: return "Asesor no encontrado", 404
        asesor = asesor_r.data[0]
        asesor['activo'] = bool(asesor.get('activo', False))
        leads_r = supabase.table("leads").select("*").eq("asesor_id", asesor_id).eq("vendedor", id_clean).order("score", desc=True).execute()
        leads = leads_r.data or []
        total = len(leads)
        clientes = sum(1 for l in leads if 'CLIENTE' in l.get('clasificacion', ''))
        calientes = sum(1 for l in leads if l.get('temperatura') in ['MUY_CALIENTE', 'CALIENTE'])
        tasa = round((clientes / total * 100), 1) if total > 0 else 0
        hoy = datetime.now()
        for lead in leads:
            try:
                fecha = datetime.strptime(lead.get("fecha", "").split(" ")[0], "%Y-%m-%d")
                lead['dias'] = (hoy - fecha).days
            except:
                lead['dias'] = 0
        color = vendedor.get('color_primario', '#667eea')
        return render_template("asesor_detalle.html",
                               asesor=asesor, leads=leads, vendedor=vendedor,
                               cliente_id=id_clean, color=color,
                               total=total, clientes=clientes,
                               calientes=calientes, tasa=tasa,
                               idioma_actual=session.get('idioma', get_idioma_default(vendedor)))
    except Exception as e:
        return f"Error: {e}", 500

@app.route("/leads/<cliente_id>/asignar/<int:lead_id>", methods=["POST"])
def asignar_asesor_lead(cliente_id, lead_id):
    id_clean = cliente_id.lower()
    # ✅ Antes solo el dueño podía reasignar leads; ahora un gerente también
    # puede (parte del rol), pero un asesor normal sigue sin poder.
    if session.get("cliente") != id_clean or not puede_ver_todo():
        return "No autorizado", 403
    verificar_csrf()
    try:
        asesor_id = request.form.get("asesor_id")
        # ✅ Se agrega .eq("vendedor", id_clean) — antes esta ruta actualizaba
        # cualquier lead por id sin verificar que perteneciera a este cliente.
        if asesor_id:
            supabase.table("leads").update({"asesor_id": int(asesor_id)}).eq("id", lead_id).eq("vendedor", id_clean).execute()
        else:
            supabase.table("leads").update({"asesor_id": None}).eq("id", lead_id).eq("vendedor", id_clean).execute()
    except Exception as e:
        print(f"❌ Error asignando asesor: {e}")
    return redirect(url_for('historial', cliente_id=id_clean))

@app.route("/leads/<cliente_id>/nota/<int:lead_id>", methods=["POST"])
def guardar_nota(cliente_id, lead_id):
    id_clean = cliente_id.lower()
    if session.get("cliente") != id_clean:
        return "No autorizado", 403
    token_header = request.headers.get('X-CSRF-Token') or request.form.get('csrf_token')
    if not token_header or not secrets.compare_digest(token_header, session.get('csrf_token', '')):
        return jsonify({"ok": False, "error": "CSRF"}), 403
    try:
        nota = request.form.get("nota", "").strip()
        # ✅ Se agrega .eq("vendedor", id_clean) — antes cualquier cliente logueado
        # podía editar la nota de un lead ajeno cambiando el id en la petición.
        supabase.table("leads").update({
            "notas": nota,
            "ultimo_contacto": datetime.now().strftime("%Y-%m-%d %H:%M")
        }).eq("id", lead_id).eq("vendedor", id_clean).execute()
        return jsonify({"ok": True})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500

@app.route("/leads/<cliente_id>/respuesta/<int:lead_id>")
def respuesta_sugerida(cliente_id, lead_id):
    id_clean = cliente_id.lower()
    if session.get("cliente") != id_clean:
        return "No autorizado", 403
    try:
        lang = session.get('idioma', 'es')
        # ✅ Se agrega .eq("vendedor", id_clean) — antes se podía leer el lead
        # (nombre, teléfono, presupuesto, etc.) de cualquier otro cliente por id.
        resultado = supabase.table("leads").select("*").eq("id", lead_id).eq("vendedor", id_clean).execute()
        if resultado.data:
            respuestas = generar_respuesta_sugerida(resultado.data[0], lang)
            return jsonify({"respuestas": respuestas})
        return jsonify({"respuestas": []}), 404
    except Exception as e:
        return jsonify({"respuestas": []}), 500

@app.route("/leads/<cliente_id>/etapa/<int:lead_id>", methods=["POST"])
def actualizar_etapa(cliente_id, lead_id):
    id_clean = cliente_id.lower()
    if session.get("cliente") != id_clean:
        return "No autorizado", 403
    token_header = request.headers.get('X-CSRF-Token') or request.form.get('csrf_token')
    if not token_header or not secrets.compare_digest(token_header, session.get('csrf_token', '')):
        return jsonify({"ok": False, "error": "CSRF"}), 403
    try:
        nueva_etapa = request.form.get("etapa", "nuevo")
        etapas_validas = ['nuevo', 'contactado', 'visita', 'propuesta', 'cerrado']
        if nueva_etapa not in etapas_validas:
            return "Etapa inválida", 400
        # ✅ Se agrega .eq("vendedor", id_clean) — antes cualquier cliente logueado
        # podía mover de etapa el lead de otra inmobiliaria cambiando el id.
        supabase.table("leads").update({"etapa": nueva_etapa}).eq("id", lead_id).eq("vendedor", id_clean).execute()
        return jsonify({"ok": True, "etapa": nueva_etapa})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500

# ============================================================
# ✅ AGENDA DE VISITAS
# ============================================================

@app.route("/visitas/<cliente_id>/nueva/<int:lead_id>", methods=["POST"])
def crear_visita(cliente_id, lead_id):
    id_clean = cliente_id.lower()
    if session.get("cliente") != id_clean:
        return jsonify({"ok": False, "error": "No autorizado"}), 403
    verificar_csrf()
    # ✅ Plan: la agenda de visitas es de planes Profesional en adelante
    bloqueo = bloqueo_funcion(id_clean, 'visitas', como_json=True)
    if bloqueo:
        return bloqueo
    try:
        # ✅ Se verifica que el lead pertenezca a este cliente ANTES de crear
        # la visita — antes se podía agendar una visita sobre un lead ajeno
        # con solo cambiar el lead_id en la petición.
        lead_check = supabase.table("leads").select("id").eq("id", lead_id).eq("vendedor", id_clean).execute()
        if not lead_check.data:
            return jsonify({"ok": False, "error": "Lead no encontrado"}), 404

        fecha_str = request.form.get("fecha_visita", "").strip()
        propiedad_id = request.form.get("propiedad_id", "").strip()
        notas = request.form.get("notas", "").strip()[:500]

        if not fecha_str:
            return jsonify({"ok": False, "error": "Fecha requerida"}), 400

        try:
            fecha_visita = datetime.strptime(fecha_str, "%Y-%m-%dT%H:%M")
        except ValueError:
            return jsonify({"ok": False, "error": "Formato de fecha inválido"}), 400

        visita_data = {
            "lead_id": lead_id,
            "vendedor": id_clean,
            "propiedad_id": int(propiedad_id) if propiedad_id else None,
            "fecha_visita": fecha_visita.isoformat(),
            "notas": notas,
            "estado": "agendada"
        }
        resultado = supabase.table("visitas").insert(visita_data).execute()
        log_accion('VISITA_CREADA', f"lead_id={lead_id}", get_remote_address(), id_clean)

        # ✅ Correo 1 de 3 (obligatorio): confirmación inmediata directo al prospecto
        # Se manda en un hilo separado para que el guardado responda al instante
        # (antes, el envío de correo bloqueaba la respuesta varios segundos).
        def _enviar_confirmacion_en_segundo_plano():
            try:
                # ✅ Filtrado también por vendedor, consistente con la verificación de arriba.
                lead_r = supabase.table("leads").select("*").eq("id", lead_id).eq("vendedor", id_clean).execute()
                if lead_r.data:
                    lead = lead_r.data[0]
                    lead_email = lead.get("email", "").strip()
                    if lead_email:
                        propiedad_titulo = None
                        if propiedad_id:
                            prop_r = supabase.table("propiedades").select("titulo").eq("id", int(propiedad_id)).execute()
                            if prop_r.data:
                                propiedad_titulo = prop_r.data[0].get("titulo")
                        cliente_dato = get_cliente(id_clean)
                        lang_cliente = get_idioma_default(cliente_dato) if cliente_dato else 'es'
                        fecha_str_legible = fecha_visita.strftime("%d/%m/%Y %H:%M")
                        enviar_confirmacion_visita_prospecto(
                            id_clean, lead.get("nombre", ""), lead_email,
                            fecha_str_legible, propiedad_titulo, lang=lang_cliente
                        )
            except Exception as e:
                print(f"⚠️ Error enviando confirmación de visita al prospecto: {e}")

        threading.Thread(target=_enviar_confirmacion_en_segundo_plano, daemon=True).start()

        return jsonify({"ok": True, "visita": resultado.data[0] if resultado.data else None})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/visitas/<cliente_id>/lead/<int:lead_id>")
def obtener_visitas_lead(cliente_id, lead_id):
    id_clean = cliente_id.lower()
    if session.get("cliente") != id_clean:
        return jsonify({"ok": False, "error": "No autorizado"}), 403
    try:
        resultado = supabase.table("visitas").select("*").eq("lead_id", lead_id).eq("vendedor", id_clean).order("fecha_visita", desc=False).execute()
        return jsonify({"ok": True, "visitas": resultado.data or []})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/visitas/<cliente_id>/proximas")
def visitas_proximas(cliente_id):
    id_clean = cliente_id.lower()
    if session.get("cliente") != id_clean:
        return jsonify({"ok": False, "error": "No autorizado"}), 403
    try:
        # ✅ Se agrega .gte("fecha_visita", ahora) — antes solo filtraba por
        # estado="agendada", así que una visita vieja que nadie marcó como
        # completada/cancelada seguía apareciendo como "próxima" para siempre,
        # tapando la visita nueva si esta quedaba más lejos en el tiempo.
        ahora_iso = ahora_local_cliente(get_cliente(id_clean)).isoformat()
        resultado = supabase.table("visitas").select("*").eq("vendedor", id_clean).eq("estado", "agendada").gte("fecha_visita", ahora_iso).order("fecha_visita", desc=False).execute()
        return jsonify({"ok": True, "visitas": resultado.data or []})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/visitas/<cliente_id>/cancelar/<int:visita_id>", methods=["POST"])
def cancelar_visita(cliente_id, visita_id):
    id_clean = cliente_id.lower()
    if session.get("cliente") != id_clean:
        return jsonify({"ok": False, "error": "No autorizado"}), 403
    verificar_csrf()
    try:
        supabase.table("visitas").update({"estado": "cancelada"}).eq("id", visita_id).eq("vendedor", id_clean).execute()
        return jsonify({"ok": True})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/propiedades/<cliente_id>/lista")
def propiedades_lista_json(cliente_id):
    id_clean = cliente_id.lower()
    if session.get("cliente") != id_clean:
        return jsonify({"ok": False, "error": "No autorizado"}), 403
    try:
        resultado = supabase.table("propiedades").select("id,titulo").eq("vendedor", id_clean).eq("estado", "disponible").order("titulo").execute()
        return jsonify({"ok": True, "propiedades": resultado.data or []})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


# ============================================================
# ✅ NOTIFICACIONES PUSH — rutas
# ============================================================

@app.route("/sw.js")
def service_worker():
    """
    El service worker debe servirse en la raíz del sitio (no en /static/)
    para que su 'scope' cubra todas las páginas del dashboard. Escucha el
    evento 'push' del navegador y muestra la notificación del sistema.
    """
    sw_code = """
self.addEventListener('push', function(event) {
    let data = {title: 'IPOX', body: 'Tienes una notificación nueva.', url: '/'};
    try { data = event.data.json(); } catch (e) {}
    event.waitUntil(
        self.registration.showNotification(data.title, {
            body: data.body,
            icon: '/static/icono-notif.png',
            badge: '/static/icono-notif.png',
            data: { url: data.url || '/' }
        })
    );
});

self.addEventListener('notificationclick', function(event) {
    event.notification.close();
    const url = (event.notification.data && event.notification.data.url) || '/';
    event.waitUntil(clients.openWindow(url));
});
"""
    return app.response_class(sw_code, mimetype="application/javascript")

@app.route("/push/vapid-public-key")
def push_vapid_public_key():
    if not session.get("cliente"):
        return jsonify({"ok": False, "error": "No autorizado"}), 403
    if not _PUSH_CONFIGURADO:
        return jsonify({"ok": False, "error": "Notificaciones push no configuradas"}), 503
    return jsonify({"ok": True, "publicKey": VAPID_PUBLIC_KEY})

@app.route("/push/subscribe/<cliente_id>", methods=["POST"])
def push_subscribe(cliente_id):
    id_clean = cliente_id.lower()
    if session.get("cliente") != id_clean:
        return jsonify({"ok": False, "error": "No autorizado"}), 403
    bloqueo = bloqueo_funcion(id_clean, 'push', como_json=True)
    if bloqueo:
        return bloqueo
    verificar_csrf()
    try:
        data = request.get_json(silent=True) or {}
        endpoint = data.get("endpoint", "")
        keys = data.get("keys", {})
        p256dh = keys.get("p256dh", "")
        auth = keys.get("auth", "")
        if not endpoint or not p256dh or not auth:
            return jsonify({"ok": False, "error": "Datos de suscripción incompletos"}), 400
        # ✅ El dueño se guarda con asesor_id=None; un asesor con su propio id
        # — así enviar_push_notification() sabe a quién dirigir cada aviso.
        asesor_id = session.get("asesor_id")
        # Evita duplicados: si el mismo endpoint ya existe, lo actualiza en vez de duplicar.
        existente = supabase.table("push_subscriptions").select("id").eq("endpoint", endpoint).execute()
        if existente.data:
            supabase.table("push_subscriptions").update({
                "cliente_id": id_clean, "asesor_id": asesor_id,
                "p256dh": p256dh, "auth": auth
            }).eq("endpoint", endpoint).execute()
        else:
            supabase.table("push_subscriptions").insert({
                "cliente_id": id_clean, "asesor_id": asesor_id,
                "endpoint": endpoint, "p256dh": p256dh, "auth": auth
            }).execute()
        return jsonify({"ok": True})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500

@app.route("/push/unsubscribe/<cliente_id>", methods=["POST"])
def push_unsubscribe(cliente_id):
    id_clean = cliente_id.lower()
    if session.get("cliente") != id_clean:
        return jsonify({"ok": False, "error": "No autorizado"}), 403
    verificar_csrf()
    try:
        data = request.get_json(silent=True) or {}
        endpoint = data.get("endpoint", "")
        if endpoint:
            supabase.table("push_subscriptions").delete().eq("endpoint", endpoint).eq("cliente_id", id_clean).execute()
        return jsonify({"ok": True})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


# ============================================================
# ✅ PORTAL DEL PROSPECTO
# ============================================================

@app.route("/portal-link/<cliente_id>/<int:lead_id>")
def obtener_link_portal(cliente_id, lead_id):
    id_clean = cliente_id.lower()
    if session.get("cliente") != id_clean:
        return jsonify({"ok": False, "error": "No autorizado"}), 403
    bloqueo = bloqueo_funcion(id_clean, 'portal', como_json=True)
    if bloqueo:
        return bloqueo
    try:
        lead_r = supabase.table("leads").select("*").eq("id", lead_id).eq("vendedor", id_clean).execute()
        if not lead_r.data:
            return jsonify({"ok": False, "error": "Lead no encontrado"}), 404
        lead = lead_r.data[0]
        token = get_o_crear_token_portal(lead)
        link = url_for('portal_prospecto', token=token, _external=True)
        return jsonify({"ok": True, "link": link})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500

@app.route("/mi-busqueda/<token>")
def portal_prospecto(token):
    try:
        lead_r = supabase.table("leads").select("*").eq("token_portal", token).execute()
        if not lead_r.data:
            return "Enlace no válido o expirado.", 404
        lead = lead_r.data[0]

        vendedor = get_cliente(lead["vendedor"])
        if not vendedor:
            return "Error 404", 404
        # ✅ Plan: si el plan de la inmobiliaria ya no incluye el portal, el enlace deja de abrir
        if 'portal' not in calcular_plan_info(vendedor)['funciones']:
            return "Este enlace no está disponible por ahora.", 404

        lang_default = get_idioma_default(vendedor)
        lang_solicitado = request.args.get('lang', '').strip()
        idiomas_validos = ['es', 'en', 'fr', 'de', 'pt', 'zh']
        lang = lang_solicitado if lang_solicitado in idiomas_validos else lang_default

        props_r = supabase.table("propiedades").select("*").eq("vendedor", lead["vendedor"]).eq("estado", "disponible").execute()
        propiedades_todas = props_r.data or []
        propiedades_match = buscar_propiedades_para_lead(lead, propiedades_todas)

        # ✅ Se agrega .gte("fecha_visita", ahora) — mismo fix que en el badge
        # del panel: ignora visitas viejas que quedaron marcadas "agendada".
        ahora_iso_portal = ahora_local_cliente(vendedor).isoformat()
        visita_r = supabase.table("visitas").select("*").eq("lead_id", lead["id"]).eq("estado", "agendada").gte("fecha_visita", ahora_iso_portal).order("fecha_visita", desc=False).limit(1).execute()
        visita = visita_r.data[0] if visita_r.data else None
        visita_propiedad = None
        if visita and visita.get("propiedad_id"):
            vp_r = supabase.table("propiedades").select("*").eq("id", visita["propiedad_id"]).execute()
            if vp_r.data:
                visita_propiedad = vp_r.data[0]

        return render_template("portal_prospecto.html",
                               lead=lead, vendedor=vendedor,
                               idioma_actual=lang,
                               propiedades=propiedades_match,
                               visita=visita, visita_propiedad=visita_propiedad)
    except Exception as e:
        return f"Error: {e}", 500

@app.route("/portal/<token>/confirmar-visita", methods=["POST"])
def portal_confirmar_visita(token):
    try:
        lead_r = supabase.table("leads").select("*").eq("token_portal", token).execute()
        if not lead_r.data:
            return jsonify({"ok": False, "error": "Enlace no válido"}), 404
        lead = lead_r.data[0]
        if 'portal' not in get_plan_info(lead["vendedor"])['funciones']:
            return jsonify({"ok": False, "error": "Enlace no disponible"}), 404
        # ✅ Mismo fix: solo considerar visitas futuras al confirmar/reagendar.
        ahora_iso_confirmar = ahora_local_cliente(get_cliente(lead["vendedor"])).isoformat()
        visita_r = supabase.table("visitas").select("*").eq("lead_id", lead["id"]).eq("estado", "agendada").gte("fecha_visita", ahora_iso_confirmar).order("fecha_visita", desc=False).limit(1).execute()
        if not visita_r.data:
            return jsonify({"ok": False, "error": "No hay visita agendada"}), 404
        visita = visita_r.data[0]
        accion = request.form.get("accion", "")
        if accion == "confirmar":
            supabase.table("visitas").update({"notas": (visita.get("notas") or "") + " [Confirmada por el prospecto]"}).eq("id", visita["id"]).execute()
            return jsonify({"ok": True})
        elif accion == "reagendar":
            supabase.table("visitas").update({"notas": (visita.get("notas") or "") + " [El prospecto pidió reagendar]"}).eq("id", visita["id"]).execute()
            return jsonify({"ok": True})
        return jsonify({"ok": False, "error": "Acción inválida"}), 400
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500

# ============================================================
# RUTAS PRINCIPALES
# ============================================================

def _obtener_cron_secret_o_bloquear():
    """
    Devuelve el CRON_SECRET desde variables de entorno. Si no está configurado,
    NO se usa ningún valor por defecto (antes existía un fallback hardcodeado
    visible en GitHub) — en su lugar, se bloquea la ruta devolviendo None.
    """
    return os.environ.get("CRON_SECRET")

@app.route("/cron/seguimiento/<secret_key>", methods=["GET"])
def cron_seguimiento(secret_key):
    clave_esperada = _obtener_cron_secret_o_bloquear()
    if not clave_esperada or not secrets.compare_digest(secret_key, clave_esperada):
        return "No autorizado", 403
    try:
        job_seguimiento_automatico()
        return f"✅ Seguimiento ejecutado: {datetime.now().strftime('%Y-%m-%d %H:%M')}", 200
    except Exception as e:
        return f"❌ Error: {e}", 500

@app.route("/cron/reporte-semanal/<secret_key>", methods=["GET"])
def cron_reporte_semanal(secret_key):
    clave_esperada = _obtener_cron_secret_o_bloquear()
    if not clave_esperada or not secrets.compare_digest(secret_key, clave_esperada):
        return "No autorizado", 403
    try:
        job_reporte_semanal()
        return f"✅ Revisión de reportes semanales ejecutada: {datetime.now().strftime('%Y-%m-%d %H:%M')}", 200
    except Exception as e:
        return f"❌ Error: {e}", 500

@app.route("/cron/test-reporte-semanal/<secret_key>/<cliente_id>", methods=["GET"])
def test_reporte_semanal(secret_key, cliente_id):
    """
    RUTA DE PRUEBA — fuerza el envío del reporte semanal a un cliente
    específico, sin importar el día/hora. Úsala solo para probar.
    """
    clave_esperada = _obtener_cron_secret_o_bloquear()
    if not clave_esperada or not secrets.compare_digest(secret_key, clave_esperada):
        return "No autorizado", 403
    try:
        cliente = get_cliente(cliente_id)
        if not cliente:
            return "Cliente no encontrado", 404
        resumen = generar_resumen_semanal(cliente_id)
        if resumen is None:
            return "Error generando resumen", 500
        lang_cliente = get_idioma_default(cliente)
        enviado = enviar_reporte_semanal(cliente_id, resumen, lang=lang_cliente)
        return f"✅ Reporte de prueba enviado (idioma={lang_cliente}): {enviado}", 200
    except Exception as e:
        return f"❌ Error: {e}", 500

@app.route("/cron/recordatorios-visitas/<secret_key>", methods=["GET"])
def cron_recordatorios_visitas(secret_key):
    clave_esperada = _obtener_cron_secret_o_bloquear()
    if not clave_esperada or not secrets.compare_digest(secret_key, clave_esperada):
        return "No autorizado", 403
    try:
        job_recordatorios_visitas()
        return f"✅ Recordatorios de visitas revisados: {datetime.now().strftime('%Y-%m-%d %H:%M')}", 200
    except Exception as e:
        return f"❌ Error: {e}", 500

# ============================================================
# ✅ LEGALES — política de privacidad y términos de uso
# ============================================================

# ============================================================
# ✅ LEGALES — política de privacidad y términos de uso (multi-región)
# ============================================================

def _resolver_region(vendedor, id_clean):
    """
    Determina qué región legal mostrar: usa ?region=xxx si viene en la URL
    y es válida; si no, cae al idioma de sesión/del cliente mapeado a su
    región legal más probable (LANG_TO_REGION_DEFAULT).
    """
    region_param = request.args.get('region', '').strip()
    if region_param in REGIONES:
        return region_param
    idioma = session.get('idioma', get_idioma_default(vendedor))
    return LANG_TO_REGION_DEFAULT.get(idioma, 'es-latam')

@app.route("/privacidad/<cliente_id>")
def privacidad(cliente_id):
    id_clean = cliente_id.lower()
    vendedor = get_cliente(id_clean)
    if not vendedor: return "Error 404: Vendedor no configurado.", 404
    region_key = _resolver_region(vendedor, id_clean)
    region = REGIONES[region_key]
    idioma_texto = IDIOMAS[region['idioma']]
    return render_template("privacidad.html", cliente=vendedor, cliente_id=id_clean,
                           idioma_actual=region['idioma'], t=idioma_texto, r=region,
                           region_actual=region_key, regiones=REGIONES)

@app.route("/terminos/<cliente_id>")
def terminos(cliente_id):
    id_clean = cliente_id.lower()
    vendedor = get_cliente(id_clean)
    if not vendedor: return "Error 404: Vendedor no configurado.", 404
    region_key = _resolver_region(vendedor, id_clean)
    region = REGIONES[region_key]
    idioma_texto = IDIOMAS[region['idioma']]
    return render_template("terminos.html", cliente=vendedor, cliente_id=id_clean,
                           idioma_actual=region['idioma'], t=idioma_texto, r=region,
                           region_actual=region_key, regiones=REGIONES)

@app.route("/inicio/<cliente_id>")
def inicio_formulario(cliente_id):
    id_clean = cliente_id.lower()
    vendedor = get_cliente(id_clean)
    if not vendedor: return "Error 404", 404
    return render_template("formulario_bienvenida.html", cliente=vendedor)

@app.route("/cliente/<cliente_id>")
def seleccion_idioma(cliente_id):
    id_clean = cliente_id.lower()
    vendedor = get_cliente(id_clean)
    if not vendedor: return "Error 403: Acceso denegado.", 403
    lang = session.get('idioma', request.accept_languages.best_match(['es', 'en', 'fr', 'de']) or 'es')
    textos = DICCIONARIO.get(lang, DICCIONARIO['es'])
    return render_template("bienvenida.html", cliente=vendedor, textos=textos, idioma_actual=lang)

@app.route("/form/<cliente_id>", methods=["GET","POST"])
@limiter.limit("20 per minute")
def formulario(cliente_id):
    id_clean = cliente_id.lower()
    vendedor = get_cliente(id_clean)
    if not vendedor: return "Error 404: Vendedor no configurado.", 404
    idioma_default = get_idioma_default(vendedor)
    lang = session.get('idioma', idioma_default)
    textos = DICCIONARIO.get(lang, DICCIONARIO['es'])
    if request.method == "POST":
        verificar_csrf()
        nombre = request.form.get("nombre", "").strip()
        telefono = request.form.get("telefono", "").strip()
        zona = request.form.get("zona", "").strip()
        presupuesto = request.form.get("presupuesto", "").strip()
        mensaje = request.form.get("mensaje", "").strip()
        if not nombre or not telefono or not zona or not presupuesto or not mensaje:
            return render_template("formulario.html", enviado=False, cliente_id=id_clean,
                                   textos=textos, cliente_nombre=vendedor['nombre'],
                                   idioma_actual=lang, error="Todos los campos son requeridos.")
        # ✅ Consentimiento de privacidad obligatorio — sin esto, la
        # inmobiliaria estaría capturando datos personales sin base legal.
        if not request.form.get("terminos"):
            return render_template("formulario.html", enviado=False, cliente_id=id_clean,
                                   textos=textos, cliente_nombre=vendedor['nombre'],
                                   idioma_actual=lang, error="Debes aceptar la política de privacidad para continuar.")
        # ✅ Validación de inputs — un teléfono sin dígitos suficientes no sirve
        # para WhatsApp ni para contactar al lead; lo rechazamos con un mensaje.
        if len(re.sub(r'\D', '', telefono)) < 5:
            return render_template("formulario.html", enviado=False, cliente_id=id_clean,
                                   textos=textos, cliente_nombre=vendedor['nombre'],
                                   idioma_actual=lang, error="Ingresa un teléfono válido.")
        # ✅ Preguntas de un toque (plazo, forma de pago, propósito): solo se aceptan
        # valores conocidos; cualquier otra cosa se ignora (queda vacío).
        plazo = request.form.get("plazo", "").strip()
        pago = request.form.get("pago", "").strip()
        proposito = request.form.get("proposito", "").strip()
        d = {
            "nombre": nombre[:100],
            "telefono": telefono[:30],
            "zona_interes": zona[:100],
            "presupuesto": presupuesto[:30],
            "mensaje": mensaje[:1000],
            "plazo_compra": plazo if plazo in PLAZOS_VALIDOS else None,
            "forma_pago": pago if pago in PAGOS_VALIDOS else None,
            "proposito": proposito if proposito in PROPOSITOS_VALIDOS else None,
            "vendedor": id_clean
        }
        email_prospecto = request.form.get("email", "").strip()[:150]
        # ✅ El email es opcional — si viene con formato inválido, lo
        # descartamos en vez de guardarlo (evita que después falle
        # silenciosamente el envío de correos con ese dato basura).
        if not email_valido(email_prospecto):
            email_prospecto = ""
        score_final, motivos_score = calcular_score_detallado({**d, "email": email_prospecto})
        clasificacion, temperatura = calificar_lead_profesional(score_final)
        # ✅ Registro de consentimiento — evidencia de que el lead aceptó
        # la política de privacidad: fecha, IP, y qué región/marco legal se le
        # mostró según el idioma del formulario. Esto es lo que un regulador (o
        # un abogado en caso de reclamo) pide ver primero.
        region_legal_lead = LANG_TO_REGION_DEFAULT.get(lang, 'es-latam')
        lead_data = {
            "fecha": datetime.now().strftime("%Y-%m-%d %H:%M"),
            **d,
            "clasificacion": clasificacion,
            "score": score_final,
            "score_motivos": json.dumps(motivos_score),
            "temperatura": temperatura,
            "estado": "Nuevo",
            "email": email_prospecto,
            "seguimiento_enviado": False,
            "etapa": "nuevo",
            "consentimiento_fecha": datetime.now().isoformat(),
            "consentimiento_ip": get_remote_address(),
            "consentimiento_region": region_legal_lead
        }
        try:
            supabase.table("leads").insert(lead_data).execute()
            log_accion('NUEVO_LEAD', f"cliente={id_clean} nombre={nombre}", get_remote_address(), id_clean)
            if email_prospecto:
                enviar_email_cliente(id_clean, d.get("nombre"), email_prospecto)
            notificar_vendedor_lead_nuevo(
                cliente_id=id_clean, nombre=d.get("nombre"), telefono=d.get("telefono"),
                zona=d.get("zona_interes"), presupuesto=d.get("presupuesto"),
                mensaje=d.get("mensaje"), score=score_final, email_prospecto=email_prospecto
            )
            # ✅ Notificación push al instante — este formulario no tiene asesor
            # asignado, así que la reciben el dueño y cualquier asesor suscrito.
            enviar_push_notification(
                id_clean, None,
                "🆕 Nuevo lead",
                f"{d.get('nombre')} — {d.get('zona_interes')} — score {score_final}",
                url_destino=f"/historial/{id_clean}"
            )
            return render_template("formulario.html", enviado=True, textos=textos,
                                   cliente_id=id_clean, whatsapp=vendedor['whatsapp'],
                                   cliente_nombre=vendedor['nombre'], idioma_actual=lang)
        except Exception as e:
            return f"System Synch Error: {e}", 500
    return render_template("formulario.html", enviado=False, cliente_id=id_clean,
                           textos=textos, cliente_nombre=vendedor['nombre'], idioma_actual=lang)

@app.route("/form/<cliente_id>/<asesor_usuario>", methods=["GET","POST"])
@limiter.limit("20 per minute")
def formulario_asesor(cliente_id, asesor_usuario):
    id_clean = cliente_id.lower()
    vendedor = get_cliente(id_clean)
    if not vendedor: return "Error 404: Vendedor no configurado.", 404
    asesor = None
    try:
        asesor_r = supabase.table("asesores").select("*").eq("cliente_id", id_clean)\
            .eq("usuario", asesor_usuario).eq("activo", True).execute()
        if asesor_r.data:
            asesor = asesor_r.data[0]
    except:
        pass
    idioma_default = get_idioma_default(vendedor)
    lang = session.get('idioma', idioma_default)
    textos = DICCIONARIO.get(lang, DICCIONARIO['es'])
    if request.method == "POST":
        verificar_csrf()
        nombre = request.form.get("nombre", "").strip()
        telefono = request.form.get("telefono", "").strip()
        zona = request.form.get("zona", "").strip()
        presupuesto = request.form.get("presupuesto", "").strip()
        mensaje = request.form.get("mensaje", "").strip()
        if not nombre or not telefono or not zona or not presupuesto or not mensaje:
            return render_template("formulario.html", enviado=False, cliente_id=id_clean,
                                   textos=textos, cliente_nombre=vendedor['nombre'],
                                   idioma_actual=lang, error="Todos los campos son requeridos.")
        # ✅ Consentimiento de privacidad obligatorio — sin esto, la
        # inmobiliaria estaría capturando datos personales sin base legal.
        if not request.form.get("terminos"):
            return render_template("formulario.html", enviado=False, cliente_id=id_clean,
                                   textos=textos, cliente_nombre=vendedor['nombre'],
                                   idioma_actual=lang, error="Debes aceptar la política de privacidad para continuar.")
        # ✅ Validación de inputs — un teléfono sin dígitos suficientes no sirve
        # para WhatsApp ni para contactar al lead; lo rechazamos con un mensaje.
        if len(re.sub(r'\D', '', telefono)) < 5:
            return render_template("formulario.html", enviado=False, cliente_id=id_clean,
                                   textos=textos, cliente_nombre=vendedor['nombre'],
                                   idioma_actual=lang, error="Ingresa un teléfono válido.")
        # ✅ Preguntas de un toque (plazo, forma de pago, propósito): solo se aceptan
        # valores conocidos; cualquier otra cosa se ignora (queda vacío).
        plazo = request.form.get("plazo", "").strip()
        pago = request.form.get("pago", "").strip()
        proposito = request.form.get("proposito", "").strip()
        d = {
            "nombre": nombre[:100],
            "telefono": telefono[:30],
            "zona_interes": zona[:100],
            "presupuesto": presupuesto[:30],
            "mensaje": mensaje[:1000],
            "plazo_compra": plazo if plazo in PLAZOS_VALIDOS else None,
            "forma_pago": pago if pago in PAGOS_VALIDOS else None,
            "proposito": proposito if proposito in PROPOSITOS_VALIDOS else None,
            "vendedor": id_clean
        }
        email_prospecto = request.form.get("email", "").strip()[:150]
        # ✅ El email es opcional — si viene con formato inválido, lo
        # descartamos en vez de guardarlo (evita que después falle
        # silenciosamente el envío de correos con ese dato basura).
        if not email_valido(email_prospecto):
            email_prospecto = ""
        score_final, motivos_score = calcular_score_detallado({**d, "email": email_prospecto})
        clasificacion, temperatura = calificar_lead_profesional(score_final)
        # ✅ Mismo registro de consentimiento que en formulario().
        region_legal_lead = LANG_TO_REGION_DEFAULT.get(lang, 'es-latam')
        lead_data = {
            "fecha": datetime.now().strftime("%Y-%m-%d %H:%M"),
            **d,
            "clasificacion": clasificacion,
            "score": score_final,
            "score_motivos": json.dumps(motivos_score),
            "temperatura": temperatura,
            "estado": "Nuevo",
            "email": email_prospecto,
            "seguimiento_enviado": False,
            "asesor_id": asesor["id"] if asesor else None,
            "etapa": "nuevo",
            "consentimiento_fecha": datetime.now().isoformat(),
            "consentimiento_ip": get_remote_address(),
            "consentimiento_region": region_legal_lead
        }
        try:
            supabase.table("leads").insert(lead_data).execute()
            if email_prospecto:
                enviar_email_cliente(id_clean, d.get("nombre"), email_prospecto)
            notificar_vendedor_lead_nuevo(
                cliente_id=id_clean, nombre=d.get("nombre"), telefono=d.get("telefono"),
                zona=d.get("zona_interes"), presupuesto=d.get("presupuesto"),
                mensaje=d.get("mensaje"), score=score_final, email_prospecto=email_prospecto
            )
            # ✅ Este formulario SÍ trae asesor (viene de su link personal) —
            # se dirige el push a ese asesor específico (y al dueño, siempre).
            enviar_push_notification(
                id_clean, asesor["id"] if asesor else None,
                "🆕 Nuevo lead",
                f"{d.get('nombre')} — {d.get('zona_interes')} — score {score_final}",
                url_destino=f"/historial/{id_clean}"
            )
            return render_template("formulario.html", enviado=True, textos=textos,
                                   cliente_id=id_clean, whatsapp=vendedor['whatsapp'],
                                   cliente_nombre=vendedor['nombre'], idioma_actual=lang)
        except Exception as e:
            return f"System Synch Error: {e}", 500
    return render_template("formulario.html", enviado=False, cliente_id=id_clean,
                           textos=textos, cliente_nombre=vendedor['nombre'], idioma_actual=lang)

@app.route("/historial/<cliente_id>")
def historial(cliente_id):
    id_clean = cliente_id.lower()
    if session.get("cliente") != id_clean:
        return redirect(url_for('login', cliente_id=id_clean))
    vendedor = get_cliente(id_clean)
    idioma_default = get_idioma_default(vendedor)
    idioma = session.get('idioma', idioma_default)
    textos = DICCIONARIO.get(idioma, DICCIONARIO['es'])
    query = supabase.table("leads").select("*").eq("vendedor", id_clean)
    asesor_id = session.get('asesor_id')
    # ✅ Un asesor con rol "gerente" (o el dueño) ve todos los leads de la
    # inmobiliaria; un asesor normal sigue viendo solo los suyos.
    if asesor_id and not puede_ver_todo():
        query = query.eq("asesor_id", asesor_id)
    q = request.args.get('q', '')
    if q: query = query.ilike("nombre", f"%{q}%")
    resultado = query.order("score", desc=True).execute()
    leads = resultado.data or []
    hoy = datetime.now()
    for lead in leads:
        try:
            fecha = datetime.strptime(lead.get("fecha", "").split(" ")[0], "%Y-%m-%d")
            lead['dias'] = (hoy - fecha).days
        except:
            lead['dias'] = 0
    asesores = []
    if puede_ver_todo():
        asesores = get_asesores_de_cliente(id_clean)
    return render_template("historial.html",
                           leads=leads, cliente=vendedor, textos=textos,
                           idioma_actual=idioma, asesores=asesores,
                           es_dueno=es_dueno(),
                           puede_ver_todo=puede_ver_todo(),
                           asesor_nombre=session.get('asesor_nombre', ''))

@app.route("/kanban/<cliente_id>")
def kanban(cliente_id):
    id_clean = cliente_id.lower()
    if session.get("cliente") != id_clean:
        return redirect(url_for('login', cliente_id=id_clean))
    vendedor = get_cliente(id_clean)
    if not vendedor: return "Error 404", 404
    idioma = session.get('idioma', get_idioma_default(vendedor))
    textos = DICCIONARIO.get(idioma, DICCIONARIO['es'])
    query = supabase.table("leads").select("*").eq("vendedor", id_clean)
    asesor_id = session.get('asesor_id')
    # ✅ Mismo criterio que en historial(): gerente y dueño ven todo.
    if asesor_id and not puede_ver_todo():
        query = query.eq("asesor_id", asesor_id)
    resultado = query.order("score", desc=True).execute()
    leads = resultado.data or []
    hoy = datetime.now()
    for lead in leads:
        try:
            fecha = datetime.strptime(lead.get("fecha", "").split(" ")[0], "%Y-%m-%d")
            lead['dias'] = (hoy - fecha).days
        except:
            lead['dias'] = 0
        if not lead.get('etapa'):
            lead['etapa'] = 'nuevo'
    etapas = {
        'nuevo':      [l for l in leads if l.get('etapa') == 'nuevo'],
        'contactado': [l for l in leads if l.get('etapa') == 'contactado'],
        'visita':     [l for l in leads if l.get('etapa') == 'visita'],
        'propuesta':  [l for l in leads if l.get('etapa') == 'propuesta'],
        'cerrado':    [l for l in leads if l.get('etapa') == 'cerrado'],
    }
    asesores = []
    if puede_ver_todo():
        asesores = get_asesores_de_cliente(id_clean)
    return render_template("kanban.html",
                           etapas=etapas, leads=leads,
                           cliente=vendedor, textos=textos,
                           idioma_actual=idioma, asesores=asesores,
                           es_dueno=es_dueno(),
                           puede_ver_todo=puede_ver_todo(),
                           asesor_nombre=session.get('asesor_nombre', ''))

@app.route("/inventario/<cliente_id>", methods=["GET"])
def inventario(cliente_id):
    id_clean = cliente_id.lower()
    if session.get("cliente") != id_clean:
        return redirect(url_for('login', cliente_id=id_clean))
    vendedor = get_cliente(id_clean)
    if not vendedor: return "Error 404: Vendedor no encontrado.", 404
    idioma = session.get('idioma', get_idioma_default(vendedor))
    textos = DICCIONARIO.get(idioma, DICCIONARIO['es'])
    try:
        resultado = supabase.table("propiedades").select("*").eq("vendedor", id_clean).order("created_at", desc=True).execute()
        propiedades = resultado.data or []
        # ✅ Score de calidad del listado — se calcula una vez aquí y se
        # embebe en cada propiedad para que el frontend solo lo muestre,
        # sin tener que pedirlo aparte por cada card.
        try:
            leads_r = supabase.table("leads").select("*").eq("vendedor", id_clean).execute()
            leads_activos = leads_r.data or []
        except Exception:
            leads_activos = []
        for p in propiedades:
            mismas_zona = [
                o for o in propiedades
                if o.get('id') != p.get('id') and (o.get('ubicacion') or '').strip().lower() == (p.get('ubicacion') or '').strip().lower()
            ]
            resultado_score = calcular_score_propiedad(p, mismas_zona, leads_activos)
            p['calidad_score'] = resultado_score['score']
            p['calidad_sugerencias'] = resultado_score['sugerencias']
            p['calidad_leads_match'] = resultado_score['leads_match']
        match_id = request.args.get('match', '')
        return render_template("inventario.html", cliente_id=id_clean,
                               cliente_nombre=vendedor['nombre'],
                               propiedades_json=json.dumps(propiedades),
                               textos=textos, idioma_actual=idioma,
                               match_id=match_id,
                               puede_ver_todo=puede_ver_todo(),
                               es_dueno=es_dueno())
    except Exception as e:
        return render_template("inventario.html", cliente_id=id_clean,
                               cliente_nombre=vendedor['nombre'], propiedades_json='[]',
                               textos=textos, idioma_actual=idioma, match_id='',
                               puede_ver_todo=puede_ver_todo(),
                               es_dueno=es_dueno())

@app.route("/propiedades/<cliente_id>", methods=["GET"])
def inventario_publico(cliente_id):
    id_clean = cliente_id.lower()
    vendedor = get_cliente(id_clean)
    if not vendedor: return "Error 404: No encontrado.", 404
    try:
        resultado = supabase.table("propiedades").select("*").eq("vendedor", id_clean).eq("estado", "disponible").order("created_at", desc=True).execute()
        propiedades = resultado.data or []
        idioma = session.get('idioma', get_idioma_default(vendedor))
        return render_template("inventario_publico.html", cliente_id=id_clean,
                               cliente_nombre=vendedor['nombre'], whatsapp=vendedor['whatsapp'],
                               propiedades_json=json.dumps(propiedades),
                               idioma_actual=idioma)
    except Exception as e:
        return f"Error: {e}", 500

@app.route("/agregar_propiedad/<cliente_id>", methods=["POST"])
@limiter.limit("30 per hour")
def agregar_propiedad(cliente_id):
    id_clean = cliente_id.lower()
    if session.get("cliente") != id_clean: return "Error 403: No autorizado.", 403
    # ✅ Crear propiedades es solo para dueño/gerente — antes cualquier asesor
    # logueado podía hacerlo sin restricción.
    if not puede_ver_todo(): return "Error 403: No autorizado.", 403
    verificar_csrf()
    vendedor = get_cliente(id_clean)
    if not vendedor: return "Error 404: Vendedor no encontrado.", 404
    # ✅ Plan: límite de propiedades
    bloqueo = bloqueo_limite(id_clean, 'propiedades')
    if bloqueo:
        return bloqueo
    try:
        imagenes_urls = []
        archivos = request.files.getlist("imagenes")[:7]
        for archivo in archivos:
            if not archivo_permitido(archivo):
                continue
            archivo.seek(0, 2)
            size_mb = archivo.tell() / (1024 * 1024)
            archivo.seek(0)
            if size_mb > MAX_FILE_SIZE_MB:
                continue
            resultado = cloudinary.uploader.upload(archivo,
                folder=f"bot_inmobiliaria/{id_clean}",
                transformation=[{"width": 1200, "height": 900, "crop": "limit", "quality": "auto"}])
            imagenes_urls.append(resultado["secure_url"])

        habitaciones = request.form.get("habitaciones", "").strip()
        banos = request.form.get("banos", "").strip()
        metros2 = request.form.get("metros2", "").strip()
        titulo = request.form.get("titulo", "").strip()[:200]
        ubicacion = request.form.get("ubicacion", "").strip()[:200]
        if not titulo or not ubicacion:
            return "Título y ubicación requeridos", 400

        # ✅ Validación de inputs — precio/habitaciones/baños/metros2 deben ser
        # números válidos y no negativos; antes un valor no numérico tumbaba
        # la ruta con un error 500 crudo en vez de un mensaje claro.
        try:
            precio_val = float(request.form.get("precio", 0) or 0)
            habitaciones_val = int(habitaciones) if habitaciones else None
            banos_val = float(banos) if banos else None
            metros2_val = float(metros2) if metros2 else None
        except ValueError:
            return "Precio, habitaciones, baños y metros² deben ser números válidos.", 400
        if precio_val < 0 or (habitaciones_val is not None and habitaciones_val < 0) or \
           (banos_val is not None and banos_val < 0) or (metros2_val is not None and metros2_val < 0):
            return "Los valores numéricos no pueden ser negativos.", 400

        propiedad_data = {
            "titulo": titulo,
            "descripcion": request.form.get("descripcion", "").strip()[:2000],
            "precio": precio_val,
            "ubicacion": ubicacion,
            "habitaciones": habitaciones_val,
            "banos": banos_val,
            "metros2": metros2_val,
            "imagen_url": json.dumps(imagenes_urls),
            "vendedor": id_clean, "estado": "disponible"
        }
        nueva_prop = supabase.table("propiedades").insert(propiedad_data).execute()
        log_accion('AGREGAR_PROPIEDAD', f"titulo={titulo}", get_remote_address(), id_clean)
        nuevo_id = nueva_prop.data[0]['id'] if nueva_prop.data else ''
        return redirect(url_for('inventario', cliente_id=id_clean, match=nuevo_id))
    except Exception as e:
        return f"Error: {e}", 500

@app.route("/editar_propiedad/<cliente_id>/<int:prop_id>", methods=["POST"])
def editar_propiedad(cliente_id, prop_id):
    id_clean = cliente_id.lower()
    if session.get("cliente") != id_clean: return "Error 403: No autorizado.", 403
    # ✅ Editar propiedades es solo para dueño/gerente.
    if not puede_ver_todo(): return "Error 403: No autorizado.", 403
    verificar_csrf()
    vendedor = get_cliente(id_clean)
    if not vendedor: return "Error 404: Vendedor no encontrado.", 404
    try:
        # ✅ Se agrega .eq("vendedor", id_clean) — antes esta lectura podía
        # exponer las URLs de imágenes de una propiedad de otro cliente
        # (el update final ya estaba protegido, pero esta lectura no).
        prop_actual = supabase.table("propiedades").select("imagen_url").eq("id", prop_id).eq("vendedor", id_clean).execute()
        imagenes_existentes = []
        if prop_actual.data:
            try:
                imagenes_existentes = json.loads(prop_actual.data[0].get("imagen_url", "[]"))
                if not isinstance(imagenes_existentes, list): imagenes_existentes = []
            except: pass
        espacio_disponible = max(0, 7 - len(imagenes_existentes))
        archivos = request.files.getlist("imagenes")[:espacio_disponible]
        for archivo in archivos:
            if not archivo_permitido(archivo):
                continue
            archivo.seek(0, 2)
            size_mb = archivo.tell() / (1024 * 1024)
            archivo.seek(0)
            if size_mb > MAX_FILE_SIZE_MB:
                continue
            resultado = cloudinary.uploader.upload(archivo,
                folder=f"bot_inmobiliaria/{id_clean}",
                transformation=[{"width": 1200, "height": 900, "crop": "limit", "quality": "auto"}])
            imagenes_existentes.append(resultado["secure_url"])
        habitaciones = request.form.get("habitaciones", "").strip()
        banos = request.form.get("banos", "").strip()
        metros2 = request.form.get("metros2", "").strip()
        # ✅ Misma validación que en agregar_propiedad — números válidos y no negativos.
        try:
            precio_val = float(request.form.get("precio", 0) or 0)
            habitaciones_val = int(habitaciones) if habitaciones else None
            banos_val = float(banos) if banos else None
            metros2_val = float(metros2) if metros2 else None
        except ValueError:
            return "Precio, habitaciones, baños y metros² deben ser números válidos.", 400
        if precio_val < 0 or (habitaciones_val is not None and habitaciones_val < 0) or \
           (banos_val is not None and banos_val < 0) or (metros2_val is not None and metros2_val < 0):
            return "Los valores numéricos no pueden ser negativos.", 400
        update_data = {
            "titulo": request.form.get("titulo", "").strip()[:200],
            "descripcion": request.form.get("descripcion", "").strip()[:2000],
            "precio": precio_val,
            "ubicacion": request.form.get("ubicacion", "").strip()[:200],
            "habitaciones": habitaciones_val,
            "banos": banos_val,
            "metros2": metros2_val,
            "imagen_url": json.dumps(imagenes_existentes)
        }
        supabase.table("propiedades").update(update_data).eq("id", prop_id).eq("vendedor", id_clean).execute()
        return redirect(url_for('inventario', cliente_id=id_clean))
    except Exception as e:
        return f"Error: {e}", 500

@app.route("/eliminar_propiedad/<cliente_id>/<int:prop_id>", methods=["POST"])
def eliminar_propiedad(cliente_id, prop_id):
    id_clean = cliente_id.lower()
    if session.get("cliente") != id_clean: return "Error 403: No autorizado.", 403
    # ✅ Borrar propiedades queda reservado solo al dueño (más sensible que
    # editar; un gerente puede editar pero no eliminar).
    if not es_dueno(): return "Error 403: No autorizado.", 403
    verificar_csrf()
    vendedor = get_cliente(id_clean)
    if not vendedor: return "Error 404: Vendedor no encontrado.", 404
    try:
        supabase.table("propiedades").delete().eq("id", prop_id).eq("vendedor", id_clean).execute()
        log_accion('ELIMINAR_PROPIEDAD', f"prop_id={prop_id}", get_remote_address(), id_clean)
        return redirect(url_for('inventario', cliente_id=id_clean))
    except Exception as e:
        return f"Error: {e}", 500

@app.route("/herramientas/<cliente_id>")
def herramientas(cliente_id):
    id_clean = cliente_id.lower()
    if session.get("cliente") != id_clean:
        return redirect(url_for('login', cliente_id=id_clean))
    vendedor = get_cliente(id_clean)
    if not vendedor: return "Error 404: Vendedor no encontrado.", 404
    idioma = session.get('idioma', get_idioma_default(vendedor))
    textos = DICCIONARIO.get(idioma, DICCIONARIO['es'])
    return render_template("herramientas.html", cliente=vendedor, textos=textos, idioma_actual=idioma)

@app.route("/stats/<cliente_id>")
def stats(cliente_id):
    id_clean = cliente_id.lower()
    if session.get("cliente") != id_clean:
        return redirect(url_for('login', cliente_id=id_clean))
    bloqueo = bloqueo_funcion(id_clean, 'estadisticas')
    if bloqueo:
        return bloqueo
    # ✅ Las estadísticas generales del negocio son solo para dueño/gerente —
    # antes cualquier asesor logueado podía verlas sin restricción.
    if not puede_ver_todo():
        return redirect(url_for('historial', cliente_id=id_clean))
    vendedor = get_cliente(id_clean)
    if not vendedor: return "Error 404: Vendedor no encontrado.", 404
    periodo = request.args.get('periodo', 'todo')
    stats_data = obtener_stats(id_clean, periodo)
    if stats_data is None: return "Error al obtener estadísticas.", 500
    idioma = session.get('idioma', get_idioma_default(vendedor))
    textos = DICCIONARIO.get(idioma, DICCIONARIO['es'])
    return render_template("stats.html", cliente=vendedor, stats=stats_data, textos=textos, idioma_actual=idioma)

@app.route("/descargar_pdf/<cliente_id>", methods=["GET"])
def descargar_pdf(cliente_id):
    id_clean = cliente_id.lower()
    if session.get("cliente") != id_clean: return "Error 403: No autorizado.", 403
    vendedor = get_cliente(id_clean)
    if not vendedor: return "Error 404: Vendedor no encontrado.", 404
    periodo = request.args.get('periodo', 'todo')
    idioma = session.get('idioma', get_idioma_default(vendedor))
    textos = DICCIONARIO.get(idioma, DICCIONARIO['es'])
    try:
        pdf_bytes = generar_pdf_leads(id_clean, periodo, vendedor['nombre'], textos=textos)
        if pdf_bytes is None: return "Error al generar PDF.", 500
        pdf_bytes.seek(0)
        nombre_archivo = f"Leads_{vendedor['nombre']}_{periodo}_{datetime.now().strftime('%Y%m%d')}.pdf"
        return send_file(pdf_bytes, mimetype="application/pdf", as_attachment=True, download_name=nombre_archivo)
    except Exception as e:
        return f"Error: {e}", 500

@app.route("/marcar_cliente/<cliente_id>/<int:lead_id>", methods=["POST"])
def marcar_cliente(cliente_id, lead_id):
    id_clean = cliente_id.lower()
    if session.get("cliente") != id_clean: return "Error 403: No autorizado.", 403
    verificar_csrf()
    vendedor = get_cliente(id_clean)
    if not vendedor: return "Error 404: Vendedor no encontrado.", 404
    try:
        # ✅ Se agrega .eq("vendedor", id_clean) en ambas consultas — antes se
        # podía marcar como cliente el lead de otra inmobiliaria por id.
        resultado = supabase.table("leads").select("*").eq("id", lead_id).eq("vendedor", id_clean).execute()
        if resultado.data:
            lead = resultado.data[0]
            supabase.table("leads").update({
                "temperatura": "MUY_CALIENTE", "clasificacion": "💎 CLIENTE",
                "seguimiento_enviado": True, "etapa": "cerrado"
            }).eq("id", lead_id).eq("vendedor", id_clean).execute()
            log_accion('MARCAR_CLIENTE', f"lead_id={lead_id} nombre={lead.get('nombre')}", get_remote_address(), id_clean)
            notificar_vendedor_cliente_marcado(
                cliente_id=id_clean, nombre=lead.get("nombre"), telefono=lead.get("telefono"),
                zona=lead.get("zona_interes"), presupuesto=lead.get("presupuesto")
            )
        return redirect(url_for('historial', cliente_id=id_clean))
    except Exception as e:
        return f"Error: {str(e)}", 500

@app.route("/desmarcar_cliente/<cliente_id>/<int:lead_id>", methods=["POST"])
def desmarcar_cliente(cliente_id, lead_id):
    id_clean = cliente_id.lower()
    if session.get("cliente") != id_clean: return "Error 403: No autorizado.", 403
    verificar_csrf()
    vendedor = get_cliente(id_clean)
    if not vendedor: return "Error 404: Vendedor no encontrado.", 404
    try:
        # ✅ Se agrega .eq("vendedor", id_clean) en ambas consultas — antes se
        # podía desmarcar el lead de otra inmobiliaria por id.
        resultado = supabase.table("leads").select("*").eq("id", lead_id).eq("vendedor", id_clean).execute()
        if not resultado.data: return "Lead no encontrado.", 404
        lead = resultado.data[0]
        lead_data = {
            "nombre": lead.get("nombre", ""), "telefono": lead.get("telefono", ""),
            "zona_interes": lead.get("zona_interes", ""), "presupuesto": lead.get("presupuesto", ""),
            "mensaje": lead.get("mensaje", ""), "email": lead.get("email", ""),
            "plazo_compra": lead.get("plazo_compra"), "forma_pago": lead.get("forma_pago"),
            "proposito": lead.get("proposito")
        }
        score_nuevo, motivos_nuevos = calcular_score_detallado(lead_data)
        clasificacion_nueva, temperatura_nueva = calificar_lead_profesional(score_nuevo)
        supabase.table("leads").update({
            "score": score_nuevo, "score_motivos": json.dumps(motivos_nuevos),
            "clasificacion": clasificacion_nueva,
            "temperatura": temperatura_nueva, "seguimiento_enviado": False,
            "etapa": "contactado"
        }).eq("id", lead_id).eq("vendedor", id_clean).execute()
        return redirect(url_for('historial', cliente_id=id_clean))
    except Exception as e:
        return f"Error: {str(e)}", 500

@app.route("/access/<cliente_id>")
def seleccion_idioma_login(cliente_id):
    id_clean = cliente_id.lower()
    vendedor = get_cliente(id_clean)
    if not vendedor: return "Error 403", 403
    return render_template("bienvenida_login.html", cliente=vendedor)

@app.route("/login/<cliente_id>", methods=["GET","POST"])
@limiter.limit("5 per minute", methods=["POST"])
def login(cliente_id):
    id_clean = cliente_id.lower()
    vendedor = get_cliente(id_clean)
    if not vendedor: return "Error 404", 404
    lang = session.get('idioma', get_idioma_default(vendedor))
    textos = DICCIONARIO.get(lang, DICCIONARIO['es'])
    if request.method == "POST":
        # ✅ Antes verificar_csrf() mandaba directo a un 403 sin salida si el
        # token había quedado viejo (ej. cerraste sesión en otra pestaña).
        # Ahora se regenera el token y se vuelve a mostrar el formulario con
        # un mensaje claro, sin que el usuario tenga que recargar a mano.
        if not csrf_valido():
            session.pop('csrf_token', None)
            log_accion('CSRF_RETRY', 'login', get_remote_address(), id_clean)
            return render_template("login.html", cliente=vendedor, textos=textos, idioma_actual=lang,
                                   error="Tu sesión de formulario expiró. Intenta iniciar sesión de nuevo.")
        usuario_form = request.form.get("usuario", "").strip()
        password_form = request.form.get("password", "").strip()
        if usuario_form == vendedor["usuario"] and \
           verificar_password(password_form, vendedor["password"]):
            # ✅ Si la cuenta era antigua (contraseña en texto plano), se cifra ahora.
            migrar_password_si_es_texto_plano("clientes", id_clean, password_form, vendedor["password"])
            session["cliente"] = id_clean
            session["login_time"] = datetime.now().isoformat()
            session.pop("asesor_id", None)
            session.pop("asesor_nombre", None)
            session.pop("asesor_rol", None)
            log_accion('LOGIN_OK', f"usuario={usuario_form}", get_remote_address(), id_clean)
            return redirect(url_for('seleccion_idioma', cliente_id=id_clean))
        try:
            asesores_r = supabase.table("asesores").select("*") \
                .eq("cliente_id", id_clean) \
                .eq("usuario", usuario_form) \
                .eq("activo", True).execute()
            if asesores_r.data:
                asesor = asesores_r.data[0]
                if verificar_password(password_form, asesor["password"]):
                    # ✅ Igual para asesores con contraseña antigua en texto plano.
                    migrar_password_si_es_texto_plano("asesores", asesor["id"], password_form, asesor["password"])
                    session["cliente"] = id_clean
                    session["login_time"] = datetime.now().isoformat()
                    session["asesor_id"] = asesor["id"]
                    session["asesor_nombre"] = asesor["nombre"]
                    # ✅ Guarda el rol (asesor/gerente) en sesión para que
                    # puede_ver_todo() decida qué puede ver este login.
                    session["asesor_rol"] = asesor.get("rol", "asesor")
                    log_accion('LOGIN_ASESOR_OK', f"asesor={usuario_form}", get_remote_address(), id_clean)
                    return redirect(url_for('historial', cliente_id=id_clean))
        except Exception as e:
            print(f"⚠️ Error consultando asesores: {e}")
        log_accion('LOGIN_FAIL', f"usuario={usuario_form}", get_remote_address(), id_clean)
        return render_template("login.html", error="Credenciales Invalidas", cliente=vendedor, textos=textos, idioma_actual=lang)
    return render_template("login.html", cliente=vendedor, textos=textos, idioma_actual=lang)

# ============================================================
# ✅ RECUPERACIÓN DE CONTRASEÑA
# ============================================================

ERROR_MSGS_RESET = {
    'es': {'corta': 'La contraseña debe tener al menos 6 caracteres.', 'no_coincide': 'Las contraseñas no coinciden.'},
    'en': {'corta': 'Password must be at least 6 characters.', 'no_coincide': 'Passwords do not match.'},
    'fr': {'corta': 'Le mot de passe doit contenir au moins 6 caractères.', 'no_coincide': 'Les mots de passe ne correspondent pas.'},
    'de': {'corta': 'Das Passwort muss mindestens 6 Zeichen lang sein.', 'no_coincide': 'Die Passwörter stimmen nicht überein.'},
    'pt': {'corta': 'A senha deve ter pelo menos 6 caracteres.', 'no_coincide': 'As senhas não coincidem.'},
    'zh': {'corta': '密码至少需要6个字符。', 'no_coincide': '两次输入的密码不一致。'},
}

@app.route("/recuperar/<cliente_id>", methods=["GET", "POST"])
@limiter.limit("5 per minute", methods=["POST"])
def recuperar_password(cliente_id):
    id_clean = cliente_id.lower()
    vendedor = get_cliente(id_clean)
    if not vendedor:
        return "Error 404", 404
    lang = session.get('idioma', get_idioma_default(vendedor))
    textos = DICCIONARIO.get(lang, DICCIONARIO['es'])
    mensaje = None
    if request.method == "POST":
        verificar_csrf()
        email_form = request.form.get("email", "").strip().lower()

        encontrado = False
        if email_form == (vendedor.get("email_vendedor", "") or "").strip().lower():
            token = secrets.token_urlsafe(32)
            expira = (datetime.now() + timedelta(hours=1)).isoformat()
            supabase.table("clientes").update({
                "reset_token": token, "reset_token_expira": expira
            }).eq("id", id_clean).execute()
            link = url_for('reset_password', token=token, _external=True)
            enviar_email_reset_password(id_clean, vendedor.get("nombre", ""), False, link, lang=lang)
            encontrado = True
            log_accion('RESET_PASSWORD_SOLICITADO', f"dueño cliente={id_clean}", get_remote_address(), id_clean)

        if not encontrado:
            try:
                asesores_r = supabase.table("asesores").select("*").eq("cliente_id", id_clean).execute()
                for asesor in (asesores_r.data or []):
                    if email_form == (asesor.get("email", "") or "").strip().lower():
                        token = secrets.token_urlsafe(32)
                        expira = (datetime.now() + timedelta(hours=1)).isoformat()
                        supabase.table("asesores").update({
                            "reset_token": token, "reset_token_expira": expira
                        }).eq("id", asesor["id"]).execute()
                        link = url_for('reset_password', token=token, _external=True)
                        enviar_email_reset_password(id_clean, asesor.get("nombre", ""), True, link, lang=lang)
                        encontrado = True
                        log_accion('RESET_PASSWORD_SOLICITADO', f"asesor={asesor.get('usuario')}", get_remote_address(), id_clean)
                        break
            except Exception as e:
                print(f"❌ Error buscando asesor para reset: {e}")

        # ✅ El texto de confirmación ahora lo muestra el template traducido (rt.mensaje_ok)
        mensaje = True
    return render_template("recuperar_password.html", cliente=vendedor, textos=textos,
                           idioma_actual=lang, mensaje=mensaje, cliente_id=id_clean)

@app.route("/reset-password/<token>", methods=["GET", "POST"])
@limiter.limit("10 per minute")
def reset_password(token):
    ahora = datetime.now()
    cuenta = None
    tipo = None

    try:
        r = supabase.table("clientes").select("*").eq("reset_token", token).execute()
        if r.data:
            cuenta = r.data[0]
            tipo = "cliente"
    except:
        pass

    if not cuenta:
        try:
            r = supabase.table("asesores").select("*").eq("reset_token", token).execute()
            if r.data:
                cuenta = r.data[0]
                tipo = "asesor"
        except:
            pass

    # ✅ Determinar el idioma correcto (del dueño, o del dueño del asesor)
    lang_reset = 'es'
    if cuenta and tipo:
        if tipo == "cliente":
            lang_reset = get_idioma_default(cuenta)
        else:
            cliente_padre_id = cuenta.get("cliente_id")
            cliente_padre = get_cliente(cliente_padre_id) if cliente_padre_id else None
            if cliente_padre:
                lang_reset = get_idioma_default(cliente_padre)

    token_valido = False
    if cuenta:
        expira_str = cuenta.get("reset_token_expira")
        if expira_str:
            try:
                expira_dt = datetime.fromisoformat(expira_str.replace("Z", "+00:00")).replace(tzinfo=None)
                if ahora < expira_dt:
                    token_valido = True
            except:
                pass

    if not token_valido:
        return render_template("reset_password.html", token_invalido=True, idioma_actual=lang_reset)

    error = None
    err_t = ERROR_MSGS_RESET.get(lang_reset, ERROR_MSGS_RESET['es'])
    if request.method == "POST":
        verificar_csrf()
        nueva = request.form.get("password", "").strip()
        confirmar = request.form.get("password_confirmar", "").strip()
        if len(nueva) < 6:
            error = err_t['corta']
        elif nueva != confirmar:
            error = err_t['no_coincide']
        else:
            nuevo_hash = generate_password_hash(nueva)
            tabla = "clientes" if tipo == "cliente" else "asesores"
            supabase.table(tabla).update({
                "password": nuevo_hash,
                "reset_token": None,
                "reset_token_expira": None
            }).eq("id", cuenta["id"]).execute()
            log_accion('RESET_PASSWORD_COMPLETADO', f"tipo={tipo}", get_remote_address())
            return render_template("reset_password.html", exito=True, idioma_actual=lang_reset)

    return render_template("reset_password.html", token=token, error=error, idioma_actual=lang_reset)

@app.route("/logout/<cliente_id>")
def logout(cliente_id):
    log_accion('LOGOUT', '', get_remote_address(), session.get('cliente', ''))
    # ✅ Antes usaba session.clear(), que borraba TODA la sesión — incluyendo
    # el csrf_token. Eso invalidaba el formulario de login si lo tenías
    # abierto en otra pestaña, dando "Acceso denegado" sin importar la
    # contraseña hasta recargar. Ahora solo se borran las claves de sesión
    # ligadas al login, dejando csrf_token intacto.
    for clave in ('cliente', 'login_time', 'asesor_id', 'asesor_nombre', 'asesor_rol', 'idioma'):
        session.pop(clave, None)
    return redirect(url_for('login', cliente_id=cliente_id.lower()))

@app.route("/idioma/<lang>/<proximo>/<cliente_id>")
def cambiar_idioma(lang, proximo, cliente_id):
    idiomas_validos = ['es', 'en', 'fr', 'de', 'pt', 'zh']
    if lang not in idiomas_validos:
        lang = 'es'
    session['idioma'] = lang
    return redirect(url_for(proximo, cliente_id=cliente_id.lower()))

# ============================================================
# ✅ CHATBOT CON OPENROUTER
# ============================================================

def llamar_openrouter(api_key, messages_payload):
    modelos = [
        "inclusionai/ling-3.0-tiny:free",
        "meta-llama/llama-3.3-8b-instruct:free",
        "mistralai/mistral-7b-instruct:free",
        "google/gemma-2-9b-it:free",
        "nousresearch/hermes-3-llama-3.1-405b:free",
    ]
    for modelo in modelos:
        try:
            payload = {
                "model": modelo,
                "messages": messages_payload,
                "max_tokens": 250,
                "temperature": 0.7
            }
            data = json.dumps(payload).encode('utf-8')
            req = urllib.request.Request(
                "https://openrouter.ai/api/v1/chat/completions",
                data=data,
                headers={
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {api_key}",
                    "HTTP-Referer": "https://bot-inmobiliaria-v1.onrender.com",
                    "X-Title": "IPOX"
                },
                method="POST"
            )
            with urllib.request.urlopen(req, timeout=20) as resp:
                result = json.loads(resp.read().decode('utf-8'))
            text = result["choices"][0]["message"]["content"]
            print(f"✅ OpenRouter modelo exitoso: {modelo}")
            return text
        except urllib.error.HTTPError as e:
            print(f"⚠️ OpenRouter {modelo} falló: {e.code}")
            time.sleep(1)
            continue
        except Exception as e:
            print(f"⚠️ OpenRouter {modelo} error: {e}")
            continue
    return None

@app.route("/api/chat/<cliente_id>", methods=["POST"])
@limiter.limit("30 per minute")
def chat_inmobiliario(cliente_id):
    id_clean = cliente_id.lower()
    vendedor = get_cliente(id_clean)
    if not vendedor:
        return jsonify({"response": "Lo siento, no pude conectarme."}), 200
    # ✅ Plan: el chatbot es un extra fuera de los planes (cuesta por uso)
    if 'chatbot' not in calcular_plan_info(vendedor)['funciones']:
        wa_plan = vendedor.get('whatsapp', '')
        return jsonify({"response": f"El asistente no está disponible por ahora. Escríbenos por WhatsApp: {wa_plan} 💬"}), 200
    try:
        data = request.get_json()
        if not data:
            return jsonify({"response": "Datos inválidos."}), 400
        messages = data.get("messages", [])[:20]
        lang = data.get("lang", "es")
        if lang not in ['es', 'en', 'fr', 'de', 'pt', 'zh']:
            lang = 'es'
        api_key = os.environ.get("OPENROUTER_API_KEY", "")
        if not api_key:
            return jsonify({"response": "Servicio no disponible."}), 200
        lang_nombres = {
            'es': 'español', 'en': 'English', 'fr': 'français',
            'de': 'Deutsch', 'pt': 'português', 'zh': '中文'
        }
        lang_actual = lang_nombres.get(lang, 'español')
        wa = vendedor.get('whatsapp', '')
        props_result = supabase.table("propiedades").select("*").eq("vendedor", id_clean).eq("estado", "disponible").execute()
        propiedades = props_result.data or []
        props_text = ""
        for p in propiedades[:6]:
            try:
                precio = float(p.get('precio', 0))
                line = f"• {p.get('titulo','')}: ${precio:,.0f}, {p.get('ubicacion','')}"
            except:
                line = f"• {p.get('titulo','')}: {p.get('ubicacion','')}"
            if p.get('habitaciones'): line += f", {p.get('habitaciones')}hab"
            if p.get('metros2'): line += f", {p.get('metros2')}m²"
            props_text += line + "\n"
        if not props_text:
            props_text = "Sin propiedades listadas actualmente."
        cta = {
            'es': f"¡Perfecto! 📝 Llena el formulario arriba y te llamamos hoy. O escríbenos por WhatsApp: {wa} 💬",
            'en': f"Perfect! 📝 Fill the form above and we'll call you today. Or WhatsApp: {wa} 💬",
            'fr': f"Parfait! 📝 Remplissez le formulaire ci-dessus. WhatsApp: {wa} 💬",
            'de': f"Perfekt! 📝 Füllen Sie das Formular aus. WhatsApp: {wa} 💬",
            'pt': f"Perfeito! 📝 Preencha o formulário acima. WhatsApp: {wa} 💬",
            'zh': f"太好了！📝 请填写上方表格。WhatsApp: {wa} 💬"
        }.get(lang, f"¡Perfecto! 📝 Llena el formulario arriba. WhatsApp: {wa} 💬")
        system_prompt = f"""You are a real estate advisor for {vendedor.get('nombre','')}. Respond ONLY in {lang_actual}.
PROPERTIES:
{props_text}
INSTRUCTIONS:
- In your FIRST message: greet warmly, then ask ALL these questions in ONE message: name, country, zone/city, budget, property type (house/apartment/land), timeline to buy.
- In your SECOND message: based on answers, recommend 1-2 specific properties and send this: {cta}
- Keep responses under 4 sentences. Be warm and professional like a luxury advisor.
- ONLY respond in {lang_actual}."""
        messages_recientes = messages[-4:] if len(messages) > 4 else messages
        messages_payload = [{"role": "system", "content": system_prompt}]
        for msg in messages_recientes:
            role = "user" if msg.get("role") == "user" else "assistant"
            content = str(msg.get("content", ""))[:500]
            messages_payload.append({"role": role, "content": content})
        text = llamar_openrouter(api_key, messages_payload)
        if text:
            return jsonify({"response": text})
        else:
            raise Exception("Sin respuesta")
    except Exception as e:
        print(f"❌ Error chat: {e}")
        wa = vendedor.get('whatsapp', '') if vendedor else ''
        error_msgs = {
            'es': f"Nuestro asistente está ocupado 🔧 Escríbenos por WhatsApp: {wa} 💬",
            'en': f"Our assistant is busy 🔧 WhatsApp: {wa} 💬",
            'fr': f"Notre assistant est occupé 🔧 WhatsApp: {wa} 💬",
            'de': f"Unser Assistent ist beschäftigt 🔧 WhatsApp: {wa} 💬",
            'pt': f"Nosso assistente está ocupado 🔧 WhatsApp: {wa} 💬",
            'zh': f"助手很忙 🔧 WhatsApp: {wa} 💬"
        }
        try:
            l = request.get_json(silent=True).get('lang', 'es') if request.get_json(silent=True) else 'es'
        except:
            l = 'es'
        return jsonify({"response": error_msgs.get(l, error_msgs['es'])}), 200

@app.route("/")
def index():
    return "IPOX — CRM Inmobiliario [Active Mode] 🌐🚀"

@app.errorhandler(403)
def forbidden(e):
    return "<h2>403 — Acceso denegado</h2>", 403

@app.errorhandler(413)
def archivo_muy_grande(e):
    return jsonify({"error": "Archivo demasiado grande. Máximo 20MB total."}), 413

@app.errorhandler(429)
def demasiados_intentos(e):
    return """
    <html><body style='font-family:sans-serif;text-align:center;padding:50px;background:#f8f9fa'>
    <h2 style='color:#e74c3c'>⛔ Demasiados intentos</h2>
    <p>Has excedido el límite de intentos de acceso.</p>
    <p>Por favor espera 1 minuto antes de intentar de nuevo.</p>
    </body></html>
    """, 429

if __name__ == "__main__":
    app.run(debug=False)
