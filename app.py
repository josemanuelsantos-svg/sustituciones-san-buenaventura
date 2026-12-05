"""
Servidor Web Flask y API REST para el Sistema de Sustituciones Escolares.
"""

import os
import uuid
from datetime import datetime, date, timedelta
from zoneinfo import ZoneInfo
from flask import Flask, render_template, request, jsonify, Response, send_file, send_from_directory

MADRID_TZ = ZoneInfo("Europe/Madrid")

def now_madrid() -> datetime:
    return datetime.now(MADRID_TZ)
from models import Teacher, TimeSlot, ScheduleItem, SubstitutionRecord, ActivityType
from database import Database
from engine import SubstitutionEngine
from calendar_service import CalendarService
from whatsapp_service import WhatsAppService
from email_service import EmailService
from sample_data import seed_database_if_empty

app = Flask(__name__, static_folder="static", template_folder="templates")
app.config["JSON_AS_ASCII"] = False

db = Database()
# Inicializar con datos si la base de datos está vacía
seed_database_if_empty(db, force=False)
engine = SubstitutionEngine(db)

@app.route("/favicon.ico")
def favicon():
    return send_from_directory(os.path.join(app.root_path, "static"), "favicon.ico", mimetype="image/vnd.microsoft.icon")

@app.route("/")
@app.route("/selector")
def selector():
    """Página de selección previa de usuario: Elena (Infantil) o Bea (Primaria)."""
    return render_template("selector.html")

@app.route("/primaria")
def portal_primaria():
    """Portal de gestión de sustituciones de Primaria (Bea)."""
    return render_template("index.html")

@app.route("/infantil")
def portal_infantil():
    """Portal de gestión de sustituciones de Infantil (Elena)."""
    return render_template("infantil.html")

@app.route("/api/initial-data", methods=["GET"])
def get_initial_data():
    """Devuelve los datos maestros para inicializar la interfaz rápidamente, filtrable por etapa."""
    etapa = request.args.get("etapa")
    if not etapa:
        etapa = "Primaria"
    teachers = db.get_teachers(etapa=etapa)
    slots = db.get_time_slots(etapa=etapa)
    all_subs = db.get_substitutions()
    teacher_ids = {t.id.lower() for t in teachers}
    slot_ids = {s.id for s in slots}
    
    # Obtener todas las sustituciones de esta etapa sin truncar
    substitutions = []
    for s in all_subs:
        if s.profesor_ausente_id.lower() in teacher_ids or s.periodo_id in slot_ids:
            substitutions.append(s)
        elif etapa == "Infantil" and s.periodo_id.startswith("INF_"):
            substitutions.append(s)
        elif etapa != "Infantil" and s.profesor_sustituto_id.lower() in teacher_ids and not s.periodo_id.startswith("INF_"):
            substitutions.append(s)
    
    # Calcular estadísticas de equidad
    stats = []
    for t in teachers:
        stats.append({
            "id": t.id,
            "nombre": t.nombre,
            "departamento": t.departamento,
            "etapa": t.etapa,
            "sustituciones": t.sustituciones_realizadas
        })

    # En Infantil, incluir también a los apoyos de Primaria asignados (Dani Asenjo y María Vázquez)
    if etapa == "Infantil":
        for ap_id in ["dasenjo", "mvazquez"]:
            ap = db.get_teacher(ap_id)
            if ap and ap.id.lower() not in teacher_ids:
                subs_inf = [s for s in substitutions if s.profesor_sustituto_id.lower() == ap_id and s.estado != "CANCELADA"]
                stats.append({
                    "id": ap.id,
                    "nombre": ap.nombre,
                    "departamento": "Apoyo Infantil",
                    "etapa": "Infantil",
                    "sustituciones": len(subs_inf)
                })

    stats.sort(key=lambda x: x["sustituciones"], reverse=True)

    today_str = now_madrid().date().isoformat()

    return jsonify({
        "hoy": today_str,
        "profesores": [t.to_dict() for t in teachers],
        "tramos": [s.to_dict() for s in slots],
        "ultimas_sustituciones": [s.to_dict() for s in substitutions],
        "estadisticas": stats,
        "tipos_actividad": [e.value for e in ActivityType]
    })

@app.route("/api/profesores", methods=["GET", "POST"])
def manage_teachers():
    if request.method == "POST":
        data = request.json or {}
        tid = data.get("id") or str(uuid.uuid4())[:8]
        teacher = Teacher(
            id=tid,
            nombre=data.get("nombre", "").strip(),
            telefono=data.get("telefono", "").strip(),
            email=data.get("email", "").strip(),
            departamento=data.get("departamento", "").strip(),
            etapa=data.get("etapa", "Secundaria"),
            activo=data.get("activo", True),
            sustituciones_realizadas=int(data.get("sustituciones_realizadas", 0))
        )
        teachers = [t for t in db.get_teachers() if t.id != tid]
        teachers.append(teacher)
        db.save_teachers(teachers)
        return jsonify({"success": True, "profesor": teacher.to_dict()})
    
    return jsonify([t.to_dict() for t in db.get_teachers()])

@app.route("/api/tramos", methods=["GET", "POST"])
def manage_slots():
    if request.method == "POST":
        data = request.json or []
        slots = [TimeSlot(**item) for item in data]
        db.save_time_slots(slots)
        return jsonify({"success": True, "tramos": [s.to_dict() for s in slots]})
    
    return jsonify([s.to_dict() for s in db.get_time_slots()])

@app.route("/api/horarios", methods=["GET"])
def get_horarios():
    profesor_id = request.args.get("profesor_id")
    etapa = request.args.get("etapa")
    if profesor_id:
        items = db.get_schedule_for_teacher(profesor_id)
    else:
        if not etapa:
            etapa = "Primaria"
        items = db.get_schedules(etapa=etapa)
    return jsonify([item.to_dict() for item in items])

@app.route("/api/actividad-docente", methods=["GET"])
def get_actividad_docente():
    """Devuelve la clase/actividad programada para un docente en un día y tramo concreto."""
    profesor_id = request.args.get("profesor_id")
    periodo_id = request.args.get("periodo_id")
    fecha_str = request.args.get("fecha")
    dia_str = request.args.get("dia_semana")

    if not profesor_id or not periodo_id:
        return jsonify({"encontrado": False}), 400

    if fecha_str:
        try:
            dia_semana = datetime.strptime(fecha_str, "%Y-%m-%d").weekday()
        except Exception:
            dia_semana = 0
    elif dia_str is not None:
        dia_semana = int(dia_str)
    else:
        dia_semana = 0

    item = db.get_slot_activity_for_teacher(profesor_id, dia_semana, periodo_id)
    if item:
        aula_val = item.aula or ""
        grupo_val = ""
        if any(kw in aula_val.upper() for kw in ["EP", "ESO", "INF", "BAC"]):
            grupo_val = aula_val
        return jsonify({
            "encontrado": True,
            "aula": aula_val,
            "curso_grupo": grupo_val,
            "materia": item.materia or "",
            "tipo_actividad": item.tipo_actividad,
            "descripcion": item.descripcion or ""
        })
    return jsonify({"encontrado": False})

@app.route("/api/horarios/guardar", methods=["POST"])
def save_horarios():
    """Guarda o actualiza los elementos de horario de un profesor o en lote."""
    data = request.json or {}
    profesor_id = data.get("profesor_id")
    items_data = data.get("items", [])

    if not profesor_id:
        return jsonify({"error": "profesor_id es requerido"}), 400

    current_schedules = [s for s in db.get_schedules() if s.profesor_id != profesor_id]
    for item in items_data:
        current_schedules.append(ScheduleItem(
            profesor_id=profesor_id,
            dia_semana=int(item["dia_semana"]),
            periodo_id=item["periodo_id"],
            tipo_actividad=item.get("tipo_actividad", ActivityType.LECTIVA),
            aula=item.get("aula", ""),
            materia=item.get("materia", ""),
            descripcion=item.get("descripcion", "")
        ))
    db.save_schedules(current_schedules)
    return jsonify({"success": True, "total": len(current_schedules)})

@app.route("/api/actividad-docente-multiple", methods=["POST"])
def get_actividad_docente_multiple():
    """Devuelve las clases/actividades programadas de un docente para varios tramos de un mismo día."""
    data = request.json or {}
    profesor_id = data.get("profesor_id")
    fecha_str = data.get("fecha")
    periodos = data.get("periodos", [])

    if not profesor_id or not fecha_str or not periodos:
        return jsonify({"actividades": []})

    try:
        dia_semana = datetime.strptime(fecha_str, "%Y-%m-%d").weekday()
    except Exception:
        dia_semana = 0

    slots_map = {s.id: s for s in db.get_time_slots()}
    actividades = []
    for pid in periodos:
        slot = slots_map.get(pid)
        item = db.get_slot_activity_for_teacher(profesor_id, dia_semana, pid)
        if item and item.tipo_actividad == ActivityType.LECTIVA:
            aula_val = item.aula or ""
            grupo_val = aula_val if any(kw in aula_val.upper() for kw in ["EP", "ESO", "INF", "BAC"]) else ""
            actividades.append({
                "periodo_id": pid,
                "periodo_nombre": slot.nombre if slot else pid,
                "hora_inicio": slot.hora_inicio if slot else "",
                "hora_fin": slot.hora_fin if slot else "",
                "tiene_clase_lectiva": True,
                "aula": aula_val,
                "curso_grupo": grupo_val,
                "materia": item.materia or "",
                "tipo_actividad": item.tipo_actividad
            })
        else:
            actividades.append({
                "periodo_id": pid,
                "periodo_nombre": slot.nombre if slot else pid,
                "hora_inicio": slot.hora_inicio if slot else "",
                "hora_fin": slot.hora_fin if slot else "",
                "tiene_clase_lectiva": False,
                "aula": "",
                "curso_grupo": "",
                "materia": "",
                "tipo_actividad": item.tipo_actividad if item else "DISPONIBLE"
            })

    return jsonify({"actividades": actividades})


@app.route("/api/buscar-sustitutos", methods=["POST"])
def search_substitutes():
    """
    Busca y clasifica los candidatos disponibles para cubrir una ausencia específica.
    """
    data = request.json or {}
    fecha = data.get("fecha")
    periodo_id = data.get("periodo_id")
    profesor_ausente_id = data.get("profesor_ausente_id")
    materia = data.get("materia")
    aula = data.get("aula")

    if not fecha or not periodo_id or not profesor_ausente_id:
        return jsonify({"error": "fecha, periodo_id y profesor_ausente_id son obligatorios"}), 400

    try:
        resultado = engine.find_candidates(
            fecha_str=fecha,
            periodo_id=periodo_id,
            profesor_ausente_id=profesor_ausente_id,
            materia=materia,
            aula=aula
        )
        return jsonify(resultado)
    except Exception as e:
        return jsonify({"error": str(e)}), 400


@app.route("/api/buscar-sustitutos-multiple", methods=["POST"])
def search_substitutes_multiple():
    """
    Evalúa múltiples tramos horarios (o el día completo) para un profesor ausente,
    detectando su aula y asignatura en cada hora y devolviendo los candidatos idóneos por tramo.
    """
    data = request.json or {}
    fecha = data.get("fecha")
    periodos = data.get("periodos", [])
    profesor_ausente_id = data.get("profesor_ausente_id")
    overrides = data.get("overrides", {})

    if not fecha or not periodos or not profesor_ausente_id:
        return jsonify({"error": "fecha, periodos y profesor_ausente_id son obligatorios"}), 400

    ausente = db.get_teacher(profesor_ausente_id)
    if not ausente:
        return jsonify({"error": "Profesor ausente no encontrado"}), 404

    try:
        fecha_dt = datetime.strptime(fecha, "%Y-%m-%d")
    except Exception:
        return jsonify({"error": "Formato de fecha inválido (debe ser YYYY-MM-DD)"}), 400

    dia_semana = fecha_dt.weekday()
    if dia_semana >= 5:
        return jsonify({"error": "El día seleccionado es fin de semana (sin actividad lectiva)."}), 400

    slots_all = db.get_time_slots()
    slots_map = {s.id: s for s in slots_all}
    orden_ids = [s.id for s in slots_all]

    # Ordenar los periodos según el orden cronológico oficial
    periodos_ordenados = sorted(
        list(dict.fromkeys(periodos)),
        key=lambda x: orden_ids.index(x) if x in orden_ids else 999
    )

    # Sustituciones ya existentes ese día para ese profesor ausente
    sust_dia = [
        s for s in db.get_substitutions()
        if s.fecha == fecha and s.estado != "CANCELADA"
    ]

    tramos_evaluados = []
    extra_conteo_simulado = {}
    for pid in periodos_ordenados:
        slot = slots_map.get(pid)
        if not slot:
            continue

        item = db.get_slot_activity_for_teacher(profesor_ausente_id, dia_semana, pid)
        ov = overrides.get(pid, {})

        tiene_clase = bool(item and item.tipo_actividad == ActivityType.LECTIVA)
        aula_auto = (item.aula or "") if tiene_clase else ""
        grupo_auto = aula_auto if any(kw in aula_auto.upper() for kw in ["EP", "ESO", "INF", "BAC"]) else ""
        materia_auto = (item.materia or "") if tiene_clase else ""

        aula_final = ov.get("aula") if ov.get("aula") is not None else aula_auto
        grupo_final = ov.get("curso_grupo") if ov.get("curso_grupo") is not None else grupo_auto
        materia_final = ov.get("materia") if ov.get("materia") is not None else materia_auto

        ya_asignada = next(
            (s.to_dict() for s in sust_dia if s.periodo_id == pid and s.profesor_ausente_id == profesor_ausente_id),
            None
        )

        evaluacion = engine.find_candidates(
            fecha_str=fecha,
            periodo_id=pid,
            profesor_ausente_id=profesor_ausente_id,
            materia=materia_final,
            aula=aula_final,
            extra_conteo_hoy=extra_conteo_simulado
        )

        rec_cand = evaluacion.get("recomendado")
        if tiene_clase and not ya_asignada and rec_cand and rec_cand.get("profesor"):
            rec_pid = rec_cand["profesor"]["id"]
            extra_conteo_simulado[rec_pid] = extra_conteo_simulado.get(rec_pid, 0) + 1

        tramos_evaluados.append({
            "periodo_id": pid,
            "periodo_nombre": slot.nombre,
            "hora_inicio": slot.hora_inicio,
            "hora_fin": slot.hora_fin,
            "tiene_clase_lectiva": tiene_clase,
            "tipo_actividad_ausente": item.tipo_actividad if item else "DISPONIBLE",
            "aula": aula_final,
            "curso_grupo": grupo_final,
            "materia": materia_final,
            "ya_asignada": ya_asignada,
            "recomendado": evaluacion.get("recomendado"),
            "candidatos": evaluacion.get("candidatos", []),
            "no_disponibles": evaluacion.get("no_disponibles", [])
        })

    return jsonify({
        "fecha": fecha,
        "dia_semana": dia_semana,
        "profesor_ausente": ausente.to_dict(),
        "tramos_evaluados": tramos_evaluados
    })


def _crear_registro_sustitucion(fecha, periodo_id, profesor_ausente_id, profesor_sustituto_id, aula, curso_grupo, materia, observaciones):
    """Función auxiliar que valida y registra una sustitución individual y genera sus enlaces."""
    ausente = db.get_teacher(profesor_ausente_id)
    sustituto = db.get_teacher(profesor_sustituto_id)
    slot = db.get_time_slot(periodo_id)

    if not ausente or not sustituto or not slot:
        raise ValueError("Entidades no encontradas en el sistema")

    try:
        fecha_dt = datetime.strptime(fecha, "%Y-%m-%d")
    except Exception:
        raise ValueError("Formato de fecha inválido (debe ser YYYY-MM-DD)")

    if fecha_dt.weekday() >= 5:
        raise ValueError("No se pueden registrar sustituciones en fines de semana.")

    # Comprobar conflictos de sustituto en la misma fecha (incluyendo solapamientos entre Primaria e Infantil y alias)
    slots_by_id = {ts.id: ts for ts in db.get_time_slots()}
    sust_key = engine._normalizar_persona(sustituto.id)
    todas_sust_fecha = [
        s for s in db.get_substitutions()
        if s.fecha == fecha and s.estado != "CANCELADA"
    ]
    for s in todas_sust_fecha:
        if engine._normalizar_persona(s.profesor_ausente_id) == sust_key:
            raise ValueError(f"{sustituto.nombre} figura como ausente en la jornada de hoy ({s.periodo_nombre}).")
        if engine._normalizar_persona(s.profesor_sustituto_id) == sust_key:
            if s.periodo_id == periodo_id or engine._tramos_se_solapan(slot, slots_by_id.get(s.periodo_id)):
                raise ValueError(f"{sustituto.nombre} ya cubre a {s.profesor_ausente_nombre} en {s.periodo_nombre} ({s.aula}).")

    # Comprobar si el sustituto está marcado como ausente / excursión ese día
    for aus_d in db.get_daily_absences(fecha):
        if engine._normalizar_persona(aus_d["profesor_id"]) == sust_key:
            raise ValueError(f"{sustituto.nombre} está bloqueado/a hoy ({aus_d.get('motivo', 'Ausente / Excursión')}).")

    # Comprobar si el sustituto tiene clase lectiva (en el tramo o en un tramo solapado de otra etapa)
    actividad = db.get_slot_activity_for_teacher(sustituto.id, fecha_dt.weekday(), periodo_id)
    if actividad and actividad.tipo_actividad == ActivityType.LECTIVA:
        raise ValueError(f"{sustituto.nombre} tiene clase lectiva en {slot.nombre} ({actividad.materia or actividad.aula}).")

    ahora_es = now_madrid()
    record_id = f"sub-{ahora_es.strftime('%Y%m%d%H%M%S')}-{str(uuid.uuid4())[:4]}"

    record = SubstitutionRecord(
        id=record_id,
        fecha=fecha,
        dia_semana=fecha_dt.weekday(),
        periodo_id=slot.id,
        periodo_nombre=slot.nombre,
        profesor_ausente_id=ausente.id,
        profesor_ausente_nombre=ausente.nombre,
        profesor_sustituto_id=sustituto.id,
        profesor_sustituto_nombre=sustituto.nombre,
        profesor_sustituto_telefono=sustituto.telefono,
        profesor_sustituto_email=sustituto.email,
        aula=aula or "Aula asignada",
        curso_grupo=curso_grupo or "",
        materia=materia or "",
        observaciones=observaciones or "",
        estado="ASIGNADA",
        creado_en=ahora_es.isoformat()
    )

    db.add_substitution(record)

    calendar_url = CalendarService.generate_google_calendar_url(record, slot)
    calendar_view_url = CalendarService.get_calendar_view_url()
    whatsapp_url = WhatsAppService.generate_whatsapp_url(record, slot)
    whatsapp_text = WhatsAppService.format_substitution_message(record, slot)
    email_url = EmailService.generate_mailto_url(record, slot)
    email_body = EmailService.format_email_body(record, slot)

    return {
        "record": record.to_dict(),
        "hora_inicio": slot.hora_inicio,
        "hora_fin": slot.hora_fin,
        "calendar_url": calendar_url,
        "calendar_view_url": calendar_view_url,
        "whatsapp_url": whatsapp_url,
        "whatsapp_text": whatsapp_text,
        "email_url": email_url,
        "email_body": email_body,
        "ics_url": f"/api/descargar-ics/{record.id}"
    }


@app.route("/api/asignar-sustitucion", methods=["POST"])
def assign_substitution():
    """
    Confirma y guarda una sustitución individual, generando los enlaces de Calendar, Email y WhatsApp.
    """
    data = request.json or {}
    fecha = data.get("fecha")
    periodo_id = data.get("periodo_id")
    profesor_ausente_id = data.get("profesor_ausente_id")
    profesor_sustituto_id = data.get("profesor_sustituto_id")
    aula = data.get("aula", "Sin aula")
    curso_grupo = data.get("curso_grupo", "")
    materia = data.get("materia", "")
    observaciones = data.get("observaciones", "")

    if not all([fecha, periodo_id, profesor_ausente_id, profesor_sustituto_id]):
        return jsonify({"error": "Faltan campos obligatorios para la asignación"}), 400

    try:
        res = _crear_registro_sustitucion(
            fecha=fecha,
            periodo_id=periodo_id,
            profesor_ausente_id=profesor_ausente_id,
            profesor_sustituto_id=profesor_sustituto_id,
            aula=aula,
            curso_grupo=curso_grupo,
            materia=materia,
            observaciones=observaciones
        )
        res["success"] = True
        return jsonify(res)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400


@app.route("/api/asignar-sustituciones-multiple", methods=["POST"])
def assign_substitutions_multiple():
    """
    Confirma y guarda varias sustituciones al mismo tiempo (varias horas o día completo),
    devolviendo los enlaces individuales de Calendar y Correo para cada profesor sustituto.
    """
    data = request.json or {}
    fecha = data.get("fecha")
    profesor_ausente_id = data.get("profesor_ausente_id")
    observaciones_globales = data.get("observaciones", "")
    asignaciones = data.get("asignaciones", [])

    if not fecha or not profesor_ausente_id or not asignaciones:
        return jsonify({"error": "Faltan datos obligatorios para asignar las sustituciones."}), 400

    asignadas = []
    errores = []

    for item in asignaciones:
        periodo_id = item.get("periodo_id")
        profesor_sustituto_id = item.get("profesor_sustituto_id")
        if not periodo_id or not profesor_sustituto_id:
            continue

        aula = item.get("aula") or "Aula asignada"
        curso_grupo = item.get("curso_grupo") or ""
        materia = item.get("materia") or ""
        obs = item.get("observaciones") if item.get("observaciones") is not None else observaciones_globales

        try:
            creada = _crear_registro_sustitucion(
                fecha=fecha,
                periodo_id=periodo_id,
                profesor_ausente_id=profesor_ausente_id,
                profesor_sustituto_id=profesor_sustituto_id,
                aula=aula,
                curso_grupo=curso_grupo,
                materia=materia,
                observaciones=obs
            )
            asignadas.append(creada)
        except ValueError as e:
            errores.append({"periodo_id": periodo_id, "error": str(e)})

    if not asignadas and errores:
        return jsonify({"error": errores[0]["error"], "errores": errores}), 400

    return jsonify({
        "success": True,
        "asignadas": asignadas,
        "errores": errores,
        "calendar_view_url": CalendarService.get_calendar_view_url()
    })

@app.route("/api/sustituciones", methods=["GET"])
def list_substitutions():
    etapa = request.args.get("etapa")
    slots_map = {s.id: s for s in db.get_time_slots()}
    result = []
    teachers = db.get_teachers(etapa=etapa) if etapa else None
    teacher_ids = {t.id.lower() for t in teachers} if teachers else None
    stage_slots = {s.id for s in db.get_time_slots(etapa=etapa)} if etapa else None

    for s in db.get_substitutions():
        if etapa:
            es_de_etapa = False
            if teacher_ids and s.profesor_ausente_id.lower() in teacher_ids:
                es_de_etapa = True
            elif stage_slots and s.periodo_id in stage_slots:
                es_de_etapa = True
            elif etapa == "Infantil" and s.periodo_id.startswith("INF_"):
                es_de_etapa = True
            elif etapa != "Infantil" and teacher_ids and s.profesor_sustituto_id.lower() in teacher_ids and not s.periodo_id.startswith("INF_"):
                es_de_etapa = True
            if not es_de_etapa:
                continue

        d = s.to_dict()
        slot = slots_map.get(s.periodo_id)
        d["calendar_url"] = CalendarService.generate_google_calendar_url(s, slot)
        d["whatsapp_url"] = WhatsAppService.generate_whatsapp_url(s, slot)
        d["email_url"] = EmailService.generate_mailto_url(s, slot)
        result.append(d)
    return jsonify(result)

@app.route("/api/sustituciones/<record_id>", methods=["DELETE"])
def delete_substitution(record_id):
    success = db.delete_substitution(record_id)
    if success:
        return jsonify({"success": True})
    return jsonify({"error": "Sustitución no encontrada"}), 404

@app.route("/api/sustituciones/<record_id>/candidatos", methods=["GET"])
def get_reassignment_candidates(record_id):
    record = db.get_substitution(record_id)
    if not record:
        return jsonify({"error": "Sustitución no encontrada"}), 404
    try:
        res = engine.find_candidates(
            fecha_str=record.fecha,
            periodo_id=record.periodo_id,
            profesor_ausente_id=record.profesor_ausente_id,
            materia=record.materia,
            aula=record.aula,
            ignorar_sustitucion_id=record.id
        )
        res["sustituto_actual_id"] = record.profesor_sustituto_id
        res["sustituto_actual_nombre"] = record.profesor_sustituto_nombre
        res["aula"] = record.aula
        res["materia"] = record.materia
        return jsonify(res)
    except Exception as e:
        return jsonify({"error": str(e)}), 400

@app.route("/api/sustituciones/<record_id>/reasignar", methods=["PUT"])
def reassign_substitution_route(record_id):
    record = db.get_substitution(record_id)
    if not record:
        return jsonify({"error": "Sustitución no encontrada"}), 404

    data = request.json or {}
    nuevo_sustituto_id = data.get("profesor_sustituto_id")
    if not nuevo_sustituto_id:
        return jsonify({"error": "Debes indicar el nuevo profesor sustituto"}), 400

    nuevo_sustituto = db.get_teacher(nuevo_sustituto_id)
    slot = db.get_time_slot(record.periodo_id)
    if not nuevo_sustituto or not slot:
        return jsonify({"error": "Profesor sustituto o tramo no encontrado"}), 404

    # Validar que el nuevo sustituto no tenga conflicto con otra sustitución distinta ni esté ausente
    slots_by_id = {ts.id: ts for ts in db.get_time_slots()}
    sust_key = engine._normalizar_persona(nuevo_sustituto.id)
    for s in db.get_substitutions():
        if s.fecha != record.fecha or s.estado == "CANCELADA" or s.id == record.id:
            continue
        if engine._normalizar_persona(s.profesor_ausente_id) == sust_key:
            return jsonify({"error": f"{nuevo_sustituto.nombre} figura como ausente hoy."}), 400
        if engine._normalizar_persona(s.profesor_sustituto_id) == sust_key:
            if s.periodo_id == record.periodo_id or engine._tramos_se_solapan(slot, slots_by_id.get(s.periodo_id)):
                return jsonify({"error": f"{nuevo_sustituto.nombre} ya cubre otra clase en ese horario."}), 400

    for aus_d in db.get_daily_absences(record.fecha):
        if engine._normalizar_persona(aus_d["profesor_id"]) == sust_key:
            return jsonify({"error": f"{nuevo_sustituto.nombre} está bloqueado/a hoy ({aus_d.get('motivo', 'Ausente')})."}), 400

    updated = db.reassign_substitution(record.id, nuevo_sustituto)
    d = updated.to_dict()
    d["calendar_url"] = CalendarService.generate_google_calendar_url(updated, slot)
    d["whatsapp_url"] = WhatsAppService.generate_whatsapp_url(updated, slot)
    d["email_url"] = EmailService.generate_mailto_url(updated, slot)
    return jsonify({"success": True, "record": d})

@app.route("/api/descargar-ics/<record_id>")
def download_ics(record_id):
    record = db.get_substitution(record_id)
    if not record:
        return "Sustitución no encontrada", 404
    
    slot = db.get_time_slot(record.periodo_id)
    ics_content = CalendarService.generate_ics_file_content(record, slot)

    return Response(
        ics_content,
        mimetype="text/calendar",
        headers={"Content-Disposition": f"attachment; filename=sustitucion_{record.fecha}_{record.periodo_id}.ics"}
    )

@app.route("/api/descargar-ics-multiple")
def download_ics_multiple():
    ids_param = request.args.get("ids", "")
    ids_list = [x.strip() for x in ids_param.split(",") if x.strip()]
    if not ids_list:
        return "No se indicaron IDs de sustitución", 400

    records_with_slots = []
    for rid in ids_list:
        rec = db.get_substitution(rid)
        if rec:
            slot = db.get_time_slot(rec.periodo_id)
            records_with_slots.append((rec, slot))

    if not records_with_slots:
        return "Sustituciones no encontradas", 404

    ics_content = CalendarService.generate_multi_ics_file_content(records_with_slots)
    return Response(
        ics_content,
        mimetype="text/calendar",
        headers={"Content-Disposition": "attachment; filename=sustituciones_lote.ics"}
    )

# --- AUSENCIAS DIARIAS / EXCURSIONES ---
@app.route("/api/ausencias-diarias", methods=["GET", "POST", "DELETE"])
def manage_daily_absences():
    if request.method == "GET":
        fecha = request.args.get("fecha")
        if not fecha:
            return jsonify({"error": "Falta fecha"}), 400
        return jsonify(db.get_daily_absences(fecha))

    data = request.json or {}
    fecha = data.get("fecha")
    profesor_id = data.get("profesor_id")
    motivo = data.get("motivo", "Ausente / Excursión")
    if not fecha or not profesor_id:
        return jsonify({"error": "Faltan fecha y profesor_id"}), 400

    if request.method == "POST":
        db.add_daily_absence(fecha, profesor_id, motivo)
        return jsonify({"success": True, "ausencias": db.get_daily_absences(fecha)})

    if request.method == "DELETE":
        db.remove_daily_absence(fecha, profesor_id)
        return jsonify({"success": True, "ausencias": db.get_daily_absences(fecha)})

# --- BÚSQUEDA MULTI-DÍA (RANGO DE FECHAS) ---
@app.route("/api/buscar-sustitutos-rango", methods=["POST"])
def search_substitutes_range():
    data = request.json or {}
    fecha_inicio = data.get("fecha_inicio")
    fecha_fin = data.get("fecha_fin")
    profesor_ausente_id = data.get("profesor_ausente_id")
    periodos_ids = data.get("periodos", [])

    if not fecha_inicio or not fecha_fin or not profesor_ausente_id:
        return jsonify({"error": "Faltan fecha de inicio, fecha de fin o profesor ausente."}), 400

    try:
        dt_ini = datetime.strptime(fecha_inicio, "%Y-%m-%d").date()
        dt_fin = datetime.strptime(fecha_fin, "%Y-%m-%d").date()
    except Exception:
        return jsonify({"error": "Formato de fecha inválido."}), 400

    if dt_fin < dt_ini:
        return jsonify({"error": "La fecha de fin no puede ser anterior a la de inicio."}), 400
    if (dt_fin - dt_ini).days > 14:
        return jsonify({"error": "El rango máximo permitido es de 15 días."}), 400

    ausente = db.get_teacher(profesor_ausente_id)
    if not ausente:
        return jsonify({"error": "Profesor ausente no encontrado"}), 404

    etapa = ausente.etapa or "Primaria"
    slots_etapa = db.get_time_slots(etapa=etapa)
    slots_lectivos = [s for s in slots_etapa if not s.es_recreo]
    if periodos_ids:
        slots_a_evaluar = [s for s in slots_lectivos if s.id in periodos_ids]
    else:
        slots_a_evaluar = slots_lectivos

    sustituciones_existentes = [s for s in db.get_substitutions() if s.estado != "CANCELADA"]
    dias_evaluados = []
    curr = dt_ini

    while curr <= dt_fin:
        if curr.weekday() < 5:  # Lunes a Viernes
            f_str = curr.strftime("%Y-%m-%d")
            tramos_dia = []
            extra_conteo_dia = {}
            for slot in slots_a_evaluar:
                actividad = db.get_slot_activity_for_teacher(ausente.id, curr.weekday(), slot.id)
                tiene_clase = bool(actividad and actividad.tipo_actividad == ActivityType.LECTIVA)
                if not tiene_clase:
                    continue

                ya_asignada = next(
                    (s for s in sustituciones_existentes if s.fecha == f_str and s.periodo_id == slot.id and s.profesor_ausente_id == ausente.id),
                    None
                )
                eval_res = engine.find_candidates(
                    fecha_str=f_str,
                    periodo_id=slot.id,
                    profesor_ausente_id=ausente.id,
                    materia=actividad.materia or "",
                    aula=actividad.aula or "",
                    extra_conteo_hoy=extra_conteo_dia
                )
                rec_cand = eval_res.get("recomendado")
                if not ya_asignada and rec_cand and rec_cand.get("profesor"):
                    rpid = rec_cand["profesor"]["id"]
                    extra_conteo_dia[rpid] = extra_conteo_dia.get(rpid, 0) + 1
                tramos_dia.append({
                    "fecha": f_str,
                    "periodo_id": slot.id,
                    "periodo_nombre": slot.nombre,
                    "hora_inicio": slot.hora_inicio,
                    "hora_fin": slot.hora_fin,
                    "aula": actividad.aula or "",
                    "materia": actividad.materia or "",
                    "ya_asignada": ya_asignada.to_dict() if ya_asignada else None,
                    "recomendado": eval_res.get("recomendado"),
                    "candidatos": eval_res.get("candidatos", [])
                })

            if tramos_dia:
                dias_evaluados.append({
                    "fecha": f_str,
                    "dia_semana": curr.weekday(),
                    "tramos": tramos_dia
                })
        curr += timedelta(days=1)

    return jsonify({
        "fecha_inicio": fecha_inicio,
        "fecha_fin": fecha_fin,
        "profesor_ausente": ausente.to_dict(),
        "dias_evaluados": dias_evaluados
    })

@app.route("/api/asignar-sustituciones-rango", methods=["POST"])
def assign_substitutions_range():
    data = request.json or {}
    profesor_ausente_id = data.get("profesor_ausente_id")
    observaciones_globales = data.get("observaciones", "")
    asignaciones = data.get("asignaciones", [])

    if not profesor_ausente_id or not asignaciones:
        return jsonify({"error": "Faltan datos para registrar el rango de sustituciones."}), 400

    asignadas = []
    errores = []
    for item in asignaciones:
        fecha = item.get("fecha")
        periodo_id = item.get("periodo_id")
        profesor_sustituto_id = item.get("profesor_sustituto_id")
        if not fecha or not periodo_id or not profesor_sustituto_id:
            continue
        try:
            creada = _crear_registro_sustitucion(
                fecha=fecha,
                periodo_id=periodo_id,
                profesor_ausente_id=profesor_ausente_id,
                profesor_sustituto_id=profesor_sustituto_id,
                aula=item.get("aula") or "Aula asignada",
                curso_grupo=item.get("curso_grupo") or item.get("aula") or "",
                materia=item.get("materia") or "",
                observaciones=item.get("observaciones") or observaciones_globales
            )
            asignadas.append(creada)
        except ValueError as e:
            errores.append({"fecha": fecha, "periodo_id": periodo_id, "error": str(e)})

    if not asignadas and errores:
        return jsonify({"error": errores[0]["error"], "errores": errores}), 400

    return jsonify({
        "success": True,
        "asignadas": asignadas,
        "errores": errores
    })

# --- EDICIÓN VISUAL DE CUADRANTE Y DOCENTES DE LARGA DURACIÓN ---
@app.route("/api/editar-horario-celda", methods=["POST"])
def edit_schedule_cell():
    data = request.json or {}
    profesor_id = data.get("profesor_id")
    dia_semana = data.get("dia_semana")
    periodo_id = data.get("periodo_id")
    tipo_actividad = data.get("tipo_actividad")
    aula = data.get("aula", "")
    materia = data.get("materia", "")

    if not profesor_id or dia_semana is None or not periodo_id or not tipo_actividad:
        return jsonify({"error": "Faltan datos obligatorios para editar la celda."}), 400

    item = db.update_schedule_slot(
        profesor_id=profesor_id,
        dia_semana=int(dia_semana),
        periodo_id=periodo_id,
        tipo_actividad=tipo_actividad,
        aula=aula,
        materia=materia,
        descripcion=f"{materia} en {aula}".strip() if materia or aula else ""
    )
    return jsonify({"success": True, "item": item.to_dict()})

@app.route("/api/reemplazar-docente", methods=["POST"])
def replace_teacher_details():
    data = request.json or {}
    profesor_id = data.get("profesor_id")
    nombre = data.get("nombre", "").strip()
    email = data.get("email", "").strip()
    telefono = data.get("telefono", "").strip()

    if not profesor_id or not nombre:
        return jsonify({"error": "Debes indicar el docente y el nuevo nombre completo."}), 400

    updated = db.update_teacher_details(profesor_id, nombre, email, telefono)
    if not updated:
        return jsonify({"error": "Docente no encontrado"}), 404

    return jsonify({"success": True, "profesor": updated.to_dict()})

@app.route("/api/importar-horarios", methods=["POST"])
def import_schedules():
    """
    Punto de entrada para cuando el usuario proporcione sus horarios.
    Acepta un JSON con profesores, tramos y asignaciones semanales.
    """
    data = request.json or {}
    
    # 1. Importar o actualizar profesores si vienen
    if "profesores" in data:
        teachers = [Teacher(**t) for t in data["profesores"]]
        db.save_teachers(teachers)

    # 2. Importar o actualizar tramos horarios si vienen
    if "tramos" in data:
        slots = [TimeSlot(**s) for s in data["tramos"]]
        db.save_time_slots(slots)

    # 3. Importar o actualizar matriz de horarios
    if "horarios" in data:
        schedules = [ScheduleItem(**h) for h in data["horarios"]]
        db.save_schedules(schedules)

    return jsonify({
        "success": True,
        "mensaje": "Datos importados correctamente",
        "total_profesores": len(db.get_teachers()),
        "total_tramos": len(db.get_time_slots()),
        "total_horarios": len(db.get_schedules())
    })

@app.route("/api/libres-ahora", methods=["GET"])
def get_available_now():
    etapa = request.args.get("etapa", "Primaria")
    now = now_madrid()
    dia_semana = now.weekday()
    fecha_str = now.strftime("%Y-%m-%d")
    min_total = now.hour * 60 + now.minute

    slots = [s for s in db.get_time_slots(etapa=etapa) if not s.es_recreo]
    tramo_actual = None

    def _to_min(hhmm):
        try:
            h, m = [int(x) for x in hhmm.split(":")]
            return h * 60 + m
        except Exception:
            return 0

    for s in slots:
        ini = _to_min(s.hora_inicio)
        fin = _to_min(s.hora_fin)
        if ini <= min_total < fin:
            tramo_actual = s
            break

    en_horario_lectivo = tramo_actual is not None and dia_semana < 5
    if not tramo_actual and slots:
        # Buscar el próximo tramo del día o el primero
        tramo_actual = next((s for s in slots if _to_min(s.hora_inicio) > min_total), slots[0])

    dia_consulta = dia_semana if dia_semana < 5 else 0
    libres = []

    if tramo_actual:
        teachers = db.get_teachers(active_only=True, etapa=etapa)
        susts_tramo = [
            s for s in db.get_substitutions()
            if s.fecha == fecha_str and s.periodo_id == tramo_actual.id and s.estado != "CANCELADA"
        ]
        ocupados_sust = {s.profesor_sustituto_id for s in susts_tramo}
        ausentes_hoy = {
            s.profesor_ausente_id for s in db.get_substitutions()
            if s.fecha == fecha_str and s.estado != "CANCELADA"
        }
        ausentes_hoy.update(a["profesor_id"] for a in db.get_daily_absences(fecha_str))

        for t in teachers:
            if t.id in ocupados_sust or t.id in ausentes_hoy:
                continue
            act = db.get_slot_activity_for_teacher(t.id, dia_consulta, tramo_actual.id)
            if not act or act.tipo_actividad in (ActivityType.DISPONIBLE, ActivityType.GUARDIA_AULA):
                libres.append({
                    "id": t.id,
                    "nombre": t.nombre,
                    "departamento": t.departamento,
                    "email": t.email,
                    "sustituciones_realizadas": t.sustituciones_realizadas
                })

    return jsonify({
        "hora_actual": now.strftime("%H:%M"),
        "en_horario_lectivo": en_horario_lectivo,
        "es_fin_de_semana": dia_semana >= 5,
        "tramo": tramo_actual.to_dict() if tramo_actual else None,
        "libres": libres
    })

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5055))
    print(f"Iniciando Sistema de Sustituciones Escolares en http://127.0.0.1:{port}")
    app.run(host="0.0.0.0", port=port, debug=True)
