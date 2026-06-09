"""
SRCN — Nodo Provincial
======================
Activo cuando STATION_MODE = 'provincial_node'

Responsabilidades:
  1. Recibir sync de todas las comisarías de la provincia (push-sync)
  2. Servir historial criminal de sujetos locales a comisarías (intranet)
  3. Enrutar consultas inter-provinciales al servidor central
  4. Cachear expedientes de otras provincias
  5. Propagar alertas de prófugos a todas las comisarías de la provincia
  6. Dashboard provincial para jefes y supervisores

Flujo de verificación de warrant:
  - Mismo provincia:
      Comisaría → GET /provincial/verificar/{dni}
      → nodo devuelve resultado local en < 1s
  - Otra provincia:
      Comisaría → POST /provincial/verificar-nacional
      → nodo llama al servidor central
      → central consulta la provincia emisora
      → respuesta devuelta a la comisaría en < 8s
"""
import json
import logging
import requests
from datetime import datetime, timedelta
from functools import wraps

from flask import Blueprint, render_template, jsonify, request, abort, current_app
from flask_login import login_required, current_user
from sqlalchemy import func

from app.models.models import (db, Sujeto, Detencion, Warrant, AlertaProfugo,
                                Provincia, SolicitudExpediente, CacheExpediente,
                                RegistroSync, NodoComisaria, TransferenciaDetenido)

log = logging.getLogger('srcn.provincial')
provincial_bp = Blueprint('provincial', __name__)


# ── Auth decorators ────────────────────────────────────────────
def requiere_token(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        token = request.headers.get('X-SRCN-Token', '')
        expected = current_app.config.get('SYNC_API_TOKEN', '')
        if not token or token != expected:
            return jsonify({'error': 'Token inválido'}), 401
        return f(*args, **kwargs)
    return decorated


def solo_nodo_o_admin(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        mode = current_app.config.get('STATION_MODE', '')
        if not current_user.is_authenticated:
            abort(401)
        if mode not in ('provincial_node', 'central_server', 'annobon_node'):
            abort(403)
        return f(*args, **kwargs)
    return decorated


# ── DASHBOARD PROVINCIAL ──────────────────────────────────────
@provincial_bp.route('/dashboard')
@login_required
@solo_nodo_o_admin
def dashboard():
    dias = request.args.get('dias', 30, type=int)
    fecha_inicio = datetime.utcnow() - timedelta(days=dias)

    total_sujetos      = Sujeto.query.filter_by(activo=True).count()
    total_detenciones  = Detencion.query.filter(
        Detencion.fecha_detencion >= fecha_inicio).count()
    warrants_activos   = Warrant.query.filter_by(estado='activo').count()
    alertas_activas    = AlertaProfugo.query.filter_by(activa=True).count()
    comisarias_en_linea = sum(1 for n in NodoComisaria.query.all() if n.en_linea)

    alertas = AlertaProfugo.query.filter_by(activa=True).order_by(
        AlertaProfugo.creada_en.desc()).limit(10).all()

    ultimas_detenciones = Detencion.query.order_by(
        Detencion.fecha_detencion.desc()).limit(15).all()

    return render_template('provincial/dashboard.html',
                           total_sujetos=total_sujetos,
                           total_detenciones=total_detenciones,
                           warrants_activos=warrants_activos,
                           alertas_activas=alertas_activas,
                           comisarias_en_linea=comisarias_en_linea,
                           alertas=alertas,
                           ultimas_detenciones=ultimas_detenciones,
                           dias=dias)


# ── RECIBIR SYNC DE COMISARÍA ─────────────────────────────────
@provincial_bp.route('/push-sync', methods=['POST'])
@requiere_token
def push_sync():
    """
    Endpoint principal de ingesta. Cada comisaría llama aquí
    cada 30 segundos con sus registros pendientes.
    """
    data = request.get_json()
    if not data or 'registros' not in data:
        return jsonify({'error': 'Payload inválido'}), 400

    resultados = []
    for reg in data.get('registros', []):
        tipo = reg.get('tipo')
        try:
            if tipo == 'sujeto':
                r = _upsert_sujeto(reg['datos'])
            elif tipo == 'detencion':
                r = _upsert_detencion(reg['datos'])
            elif tipo == 'warrant':
                r = _upsert_warrant(reg['datos'])
                # On new active warrant — propagate alert to all stations
                if r.get('accion') == 'creado' and reg['datos'].get('estado') == 'activo':
                    _propagar_alerta_a_comisarias(reg['datos'])
                    # Also push to central
                    _push_a_central('warrant', reg['datos'])
            else:
                r = {'ok': False, 'error': f'tipo desconocido: {tipo}'}
            resultados.append({'uuid': reg.get('uuid'), **r})
        except Exception as e:
            log.exception(f"Error procesando {tipo}/{reg.get('uuid')}")
            resultados.append({'uuid': reg.get('uuid'), 'ok': False, 'error': str(e)})

    db.session.commit()
    return jsonify({'ok': True, 'procesados': len(resultados), 'resultados': resultados})


# ── VERIFICAR DNI / WARRANT (intra-provincial) ────────────────
@provincial_bp.route('/verificar/<string:dni>', methods=['GET'])
@requiere_token
def verificar_dni(dni):
    """
    Consulta rápida intra-provincial. La comisaría llama aquí
    antes de escalar al servidor central.
    Respuesta esperada: < 1 segundo en intranet.
    """
    sujeto = Sujeto.query.filter_by(dni=dni).first()
    if not sujeto:
        # Try by UUID
        uuid = request.args.get('uuid')
        if uuid:
            sujeto = Sujeto.query.filter_by(uuid=uuid).first()

    if not sujeto:
        return jsonify({'encontrado': False, 'warrant_activo': False})

    warrant = Warrant.query.filter_by(sujeto_id=sujeto.id, estado='activo').first()
    return jsonify({
        'encontrado': True,
        'sujeto_uuid': sujeto.uuid,
        'sujeto_nombre': sujeto.nombre_completo,
        'expediente': sujeto.numero_expediente,
        'nivel_riesgo': sujeto.nivel_riesgo,
        'warrant_activo': warrant is not None,
        'warrant_uuid': warrant.uuid if warrant else None,
        'nivel_urgencia': warrant.nivel_urgencia if warrant else None,
        'provincia_emisora': warrant.provincia_emisora if warrant else None,
        'descripcion': warrant.descripcion[:300] if warrant else None,
    })


# ── VERIFICAR NACIONAL (inter-provincial vía central) ─────────
@provincial_bp.route('/verificar-nacional', methods=['POST'])
@requiere_token
def verificar_nacional():
    """
    Cuando el sujeto no está en el índice local,
    la comisaría escala aquí. El nodo provincial llama
    al servidor central para resolución nacional.
    Respuesta esperada: < 8 segundos.
    """
    data = request.get_json()
    dni  = data.get('dni', '').strip()
    uuid = data.get('uuid', '').strip()

    # Check local first (last chance)
    sujeto = None
    if dni:
        sujeto = Sujeto.query.filter_by(dni=dni).first()
    if not sujeto and uuid:
        sujeto = Sujeto.query.filter_by(uuid=uuid).first()

    if sujeto:
        warrant = Warrant.query.filter_by(sujeto_id=sujeto.id, estado='activo').first()
        if warrant:
            return jsonify({
                'resolucion': 'local',
                'encontrado': True,
                'warrant_activo': True,
                'sujeto_nombre': sujeto.nombre_completo,
                'provincia_emisora': warrant.provincia_emisora,
                'nivel_urgencia': warrant.nivel_urgencia,
                'descripcion': warrant.descripcion[:300],
            })

    # Escalate to central
    central_url = current_app.config.get('CENTRAL_SERVER_URL', '')
    token       = current_app.config.get('SYNC_API_TOKEN', '')
    if not central_url:
        return jsonify({'resolucion': 'sin_central', 'encontrado': False,
                        'error': 'Servidor central no configurado'}), 503

    try:
        r = requests.post(
            central_url.rstrip('/') + '/api/nacional/verificar',
            json={'dni': dni, 'uuid': uuid},
            headers={'X-SRCN-Token': token},
            timeout=7,
            verify=False
        )
        if r.ok:
            result = r.json()
            result['resolucion'] = 'nacional'
            # Cache result locally if found
            if result.get('encontrado') and result.get('datos_sujeto'):
                _cachear_expediente_externo(result)
            return jsonify(result)
        return jsonify({'resolucion': 'error_central', 'encontrado': False,
                        'status': r.status_code}), 502
    except requests.exceptions.Timeout:
        return jsonify({'resolucion': 'timeout', 'encontrado': False,
                        'error': 'Servidor central no responde'}), 504
    except requests.exceptions.RequestException as e:
        log.error(f"Error contactando central: {e}")
        return jsonify({'resolucion': 'error', 'encontrado': False}), 503


# ── RECIBIR ALERTA PRÓFUGO DEL CENTRAL ───────────────────────
@provincial_bp.route('/recibir-alerta', methods=['POST'])
@requiere_token
def recibir_alerta():
    """
    El servidor central propaga alertas aquí.
    El nodo provincial las retransmite a todas sus comisarías.
    """
    data = request.get_json()
    if not data:
        return jsonify({'error': 'Datos inválidos'}), 400

    # Upsert alerta local
    existente = AlertaProfugo.query.filter_by(uuid=data.get('uuid')).first()
    if existente:
        existente.activa = data.get('activa', existente.activa)
        db.session.commit()
    else:
        alerta = AlertaProfugo(
            uuid=data['uuid'],
            warrant_uuid=data['warrant_uuid'],
            sujeto_uuid=data['sujeto_uuid'],
            sujeto_dni=data.get('sujeto_dni'),
            sujeto_nombres=data.get('sujeto_nombres'),
            sujeto_apellidos=data.get('sujeto_apellidos'),
            huella_hash=data.get('huella_hash'),
            nivel_urgencia=data.get('nivel_urgencia', 'normal'),
            provincia_origen=data.get('provincia_origen'),
            descripcion_breve=data.get('descripcion_breve'),
            activa=True,
        )
        db.session.add(alerta)
        db.session.commit()

    # Broadcast to all local stations
    _propagar_alerta_a_comisarias(data)
    return jsonify({'ok': True, 'propagado': True})


# ── SERVIR EXPEDIENTE A OTRA PROVINCIA ───────────────────────
@provincial_bp.route('/expediente/<string:sujeto_uuid>', methods=['GET'])
@requiere_token
def servir_expediente(sujeto_uuid):
    """
    El servidor central llama aquí cuando otra provincia
    solicita el historial criminal completo de un sujeto
    que pertenece a esta provincia.
    """
    sujeto = Sujeto.query.filter_by(uuid=sujeto_uuid).first()
    if not sujeto:
        return jsonify({'encontrado': False}), 404

    detenciones = [{
        'uuid': d.uuid,
        'fecha_detencion': d.fecha_detencion.isoformat(),
        'motivo': d.motivo,
        'lugar_detencion': d.lugar_detencion,
        'estado': d.estado,
        'comisaria_codigo': d.comisaria.codigo if d.comisaria else None,
        'cargos': [{'nombre': c.categoria.nombre, 'gravedad': c.categoria.gravedad,
                    'estado': c.estado} for c in d.cargos]
    } for d in sujeto.detenciones.limit(50).all()]

    warrants = [{
        'uuid': w.uuid,
        'provincia_emisora': w.provincia_emisora,
        'descripcion': w.descripcion,
        'nivel_urgencia': w.nivel_urgencia,
        'estado': w.estado,
        'fecha_emision': w.fecha_emision.isoformat() if w.fecha_emision else None,
        'numero_judicial': w.numero_judicial,
    } for w in sujeto.warrants.all()]

    return jsonify({
        'encontrado': True,
        'datos_sujeto': {
            'uuid': sujeto.uuid,
            'numero_expediente': sujeto.numero_expediente,
            'nombres': sujeto.nombres,
            'apellidos': sujeto.apellidos,
            'dni': sujeto.dni,
            'fecha_nacimiento': sujeto.fecha_nacimiento.isoformat() if sujeto.fecha_nacimiento else None,
            'sexo': sujeto.sexo,
            'nacionalidad': sujeto.nacionalidad,
            'nivel_riesgo': sujeto.nivel_riesgo,
            'es_buscado': sujeto.es_buscado,
        },
        'detenciones': detenciones,
        'warrants': warrants,
    })


# ── ESTADO DEL NODO PROVINCIAL ────────────────────────────────
@provincial_bp.route('/estado', methods=['GET'])
@requiere_token
def estado():
    pendientes = RegistroSync.query.filter_by(estado='pendiente').count()
    warrants   = Warrant.query.filter_by(estado='activo').count()
    return jsonify({
        'ok': True,
        'nodo': current_app.config.get('STATION_CODE'),
        'provincia': current_app.config.get('PROVINCE_CODE'),
        'timestamp': datetime.utcnow().isoformat(),
        'pendientes_sync': pendientes,
        'warrants_activos': warrants,
    })


# ── HELPERS INTERNOS ──────────────────────────────────────────
def _upsert_sujeto(datos):
    existente = Sujeto.query.filter_by(uuid=datos['uuid']).first()
    if existente:
        # Update buscado flag if changed
        existente.es_buscado = datos.get('es_buscado', existente.es_buscado)
        existente.nivel_riesgo = datos.get('nivel_riesgo', existente.nivel_riesgo)
        return {'ok': True, 'accion': 'actualizado'}
    s = Sujeto(
        uuid=datos['uuid'],
        numero_expediente=_safe_expediente(datos.get('numero_expediente', datos['uuid'][:8])),
        dni=datos.get('dni'),
        nombres=datos['nombres'],
        apellidos=datos['apellidos'],
        fecha_nacimiento=_parse_date(datos.get('fecha_nacimiento')),
        sexo=datos.get('sexo'),
        nacionalidad=datos.get('nacionalidad'),
        huella_hash=datos.get('huella_hash'),
        nivel_riesgo=datos.get('nivel_riesgo', 'bajo'),
        es_buscado=datos.get('es_buscado', False),
        provincia_warrant=datos.get('provincia_warrant'),
        direccion=datos.get('direccion'),
        telefono=datos.get('telefono'),
        sincronizado=True,
    )
    db.session.add(s)
    return {'ok': True, 'accion': 'creado'}


def _upsert_detencion(datos):
    existente = Detencion.query.filter_by(uuid=datos['uuid']).first()
    if existente:
        existente.estado = datos.get('estado', existente.estado)
        return {'ok': True, 'accion': 'actualizado'}
    sujeto = Sujeto.query.filter_by(uuid=datos['sujeto_uuid']).first()
    if not sujeto:
        return {'ok': False, 'error': 'sujeto_no_encontrado'}
    d = Detencion(
        uuid=datos['uuid'],
        sujeto_id=sujeto.id,
        comisaria_id=1,  # placeholder — linked by codigo in production
        agente_id=1,
        fecha_detencion=_parse_dt(datos.get('fecha_detencion')) or datetime.utcnow(),
        lugar_detencion=datos.get('lugar_detencion'),
        motivo=datos.get('motivo', ''),
        descripcion=datos.get('descripcion'),
        estado=datos.get('estado', 'activo'),
        sincronizado=True,
    )
    db.session.add(d)
    return {'ok': True, 'accion': 'creado'}


def _upsert_warrant(datos):
    existente = Warrant.query.filter_by(uuid=datos['uuid']).first()
    if existente:
        existente.estado = datos.get('estado', existente.estado)
        if datos.get('fecha_ejecucion'):
            existente.fecha_ejecucion = _parse_dt(datos['fecha_ejecucion'])
        return {'ok': True, 'accion': 'actualizado'}
    sujeto = Sujeto.query.filter_by(uuid=datos['sujeto_uuid']).first()
    if not sujeto:
        return {'ok': False, 'error': 'sujeto_no_encontrado'}
    w = Warrant(
        uuid=datos['uuid'],
        sujeto_id=sujeto.id,
        provincia_emisora=datos['provincia_emisora'],
        numero_judicial=datos.get('numero_judicial'),
        juez_emisor=datos.get('juez_emisor'),
        descripcion=datos.get('descripcion', ''),
        nivel_urgencia=datos.get('nivel_urgencia', 'normal'),
        estado=datos.get('estado', 'activo'),
        fecha_emision=_parse_dt(datos.get('fecha_emision')) or datetime.utcnow(),
        fecha_expiracion=_parse_dt(datos.get('fecha_expiracion')),
        sincronizado=True,
        propagado_nacional=True,
    )
    db.session.add(w)
    # Update sujeto
    sujeto.es_buscado = (w.estado == 'activo')
    sujeto.provincia_warrant = w.provincia_emisora
    return {'ok': True, 'accion': 'creado'}


def _propagar_alerta_a_comisarias(alerta_data):
    """Retransmite alerta a todas las comisarías registradas de la provincia."""
    token = current_app.config.get('SYNC_API_TOKEN', '')
    nodos = NodoComisaria.query.filter_by(estado='activo').all()
    for nodo in nodos:
        if not nodo.lan_url:
            continue
        try:
            requests.post(
                nodo.lan_url.rstrip('/') + '/api/sync/recibir-alerta-profugo',
                json=alerta_data,
                headers={'X-SRCN-Token': token},
                timeout=4,
                verify=False
            )
        except Exception as e:
            log.warning(f"No se pudo notificar a {nodo.codigo}: {e}")


def _push_a_central(tipo, datos):
    """Notifica al servidor central de un nuevo warrant para difusión nacional."""
    central_url = current_app.config.get('CENTRAL_SERVER_URL', '')
    token       = current_app.config.get('SYNC_API_TOKEN', '')
    if not central_url:
        return
    try:
        requests.post(
            central_url.rstrip('/') + f'/api/nacional/recibir-{tipo}',
            json=datos,
            headers={'X-SRCN-Token': token},
            timeout=6,
            verify=False
        )
    except Exception as e:
        log.error(f"Error pushing {tipo} to central: {e}")


def _cachear_expediente_externo(result):
    """Guarda en caché local el expediente recibido del central."""
    try:
        sujeto_data = result.get('datos_sujeto', {})
        uuid = sujeto_data.get('uuid')
        if not uuid:
            return
        existente = CacheExpediente.query.filter_by(sujeto_uuid=uuid, activo=True).first()
        if existente:
            return
        cache = CacheExpediente(
            sujeto_uuid=uuid,
            provincia_origen=result.get('provincia_origen', ''),
            datos_sujeto=json.dumps(sujeto_data),
            datos_detenciones=json.dumps(result.get('detenciones', [])),
            datos_warrants=json.dumps(result.get('warrants', [])),
            creado_en=datetime.utcnow(),
            expira_en=datetime.utcnow() + timedelta(
                days=current_app.config.get('CACHE_EXPEDIENTE_DIAS', 30)
            ),
            activo=True,
        )
        db.session.add(cache)
        db.session.commit()
    except Exception as e:
        log.error(f"Error cacheando expediente externo: {e}")


def _safe_expediente(numero):
    existente = Sujeto.query.filter_by(numero_expediente=numero).first()
    if not existente:
        return numero
    import random
    return numero + '-' + str(random.randint(100, 999))


def _parse_date(s):
    if not s:
        return None
    try:
        return datetime.strptime(s, '%Y-%m-%d').date()
    except Exception:
        return None


def _parse_dt(s):
    if not s:
        return None
    try:
        return datetime.fromisoformat(s)
    except Exception:
        return None
