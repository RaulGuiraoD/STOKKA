# inventario/demo.py
# ==============================================================================
# ACCESO DE PRUEBA
# Todos entran con el mismo usuario y contraseña, que son públicos, pero cada
# entrada recibe su propia empresa con datos inventados. Así cada visitante puede
# tocarlo todo sin ver ni estropear lo que hace otro.
# Las empresas de prueba se borran solas pasadas 24 horas.
# ==============================================================================
import random
import uuid
from datetime import date, timedelta

from django.contrib.auth.hashers import make_password
from django.db import transaction
from django.utils import timezone

from .models import Empresa, HistorialMovimiento, Membresia, Perfil, Producto, Usuario

DEMO_EMAIL    = 'prueba@stokka.demo'
DEMO_PASSWORD = 'prueba1234'

HORAS_DE_VIDA = 24
MAX_DEMOS     = 50  # Tope para que nadie pueda llenar la base de datos

# (nombre, stock)  ·  aviso con 20 o menos, crítico con 8 o menos
PRODUCTOS = [
    ('Cinta de embalar', 84), ('Caja de cartón 40x30', 132), ('Guantes de trabajo', 18),
    ('Film estirable', 46), ('Etiquetas térmicas', 7), ('Rotulador permanente', 58),
    ('Palé europeo', 24), ('Cúter de seguridad', 3), ('Bridas de nailon', 96),
    ('Papel kraft', 37), ('Precinto impreso', 9), ('Plástico de burbujas', 51),
]

# (nombre, apellido, rol, es_fundador)  ·  el visitante entra como la primera
EQUIPO = [
    ('Usuario Prueba', '', 'dueño', True),
    ('Marcos', 'Gil', 'admin', False),
    ('Nora', 'Lahoz', 'empleado', False),
]


def _borrar(empresas):
    """Borra empresas de prueba y sus usuarios. Nunca toca una empresa real."""
    ids = list(empresas.filter(es_demo=True).values_list('id', flat=True))
    Usuario.objects.filter(username__startswith='demo-', membresias__empresa_id__in=ids).delete()
    Empresa.objects.filter(id__in=ids, es_demo=True).delete()


def limpiar_demos():
    demos  = Empresa.objects.filter(es_demo=True)
    limite = timezone.now() - timedelta(hours=HORAS_DE_VIDA)
    _borrar(demos.filter(fecha_registro__lt=limite))

    sobran = list(demos.order_by('-fecha_registro').values_list('id', flat=True)[MAX_DEMOS - 1:])
    if sobran:
        _borrar(demos.filter(id__in=sobran))


@transaction.atomic
def crear_demo():
    """Crea una empresa de prueba completa y devuelve (usuario, empresa)."""
    limpiar_demos()
    codigo = uuid.uuid4().hex[:8]
    ahora  = timezone.now()

    empresa = Empresa.objects.create(
        nombre=f'Almacenes Cierzo {codigo[:4].upper()}-{codigo[4:].upper()}',
        slug=f'demo-{codigo}',
        es_demo=True,
        plan_activo=True,
        fecha_vencimiento=date.today() + timedelta(days=30),
    )

    equipo = []
    for nombre, apellido, rol, fundador in EQUIPO:
        alias = f'demo-{codigo}-{rol.replace("ñ", "n")}'
        persona = Usuario.objects.create(
            username=alias,
            email=f'{alias}@demo.invalid',  # .invalid no existe: nunca saldrá un correo real
            first_name=nombre,
            last_name=apellido,
            email_verificado=True,
            password=make_password(None),   # Sin contraseña: solo se entra con DEMO_EMAIL
        )
        Perfil.objects.create(user=persona)
        Membresia.objects.create(usuario=persona, empresa=empresa, rol=rol, es_fundador=fundador)
        equipo.append(persona)

    productos = Producto.objects.bulk_create([
        Producto(
            nombre=nombre, referencia=f'AC-{1000 + i}', stock_actual=stock,
            umbrales_amarillo=20, umbrales_rojo=8, empresa=empresa, orden_empresa=i,
            fecha_registro=ahora - timedelta(days=i * 2, hours=i),
        )
        for i, (nombre, stock) in enumerate(PRODUCTOS, start=1)
    ])

    # Historial de la última semana. Se calcula hacia atrás desde el stock actual
    # para que cada movimiento cuadre con el siguiente.
    azar, movimientos = random.Random(codigo), []
    for p in productos:
        stock, cuando = p.stock_actual, ahora - timedelta(minutes=azar.randint(20, 900))
        for _ in range(4):
            cambio = azar.choice([-9, -6, -4, -2, 3, 5, 8, 12])
            if stock - cambio < 0:
                cambio = -cambio
            movimientos.append(HistorialMovimiento(
                producto_nombre=p.nombre, producto_id=p.id, producto_orden=p.orden_empresa,
                usuario=azar.choice(equipo), empresa=empresa, tipo_accion='AJUSTE_RAPIDO',
                cambio=cambio, stock_anterior=stock - cambio, stock_resultante=stock, fecha=cuando,
            ))
            stock  -= cambio
            cuando -= timedelta(hours=azar.randint(14, 44))

    # auto_now_add pisa la fecha al crear, así que se guarda aparte y se restaura
    fechas = [m.fecha for m in movimientos]
    movimientos = HistorialMovimiento.objects.bulk_create(movimientos)
    for m, fecha in zip(movimientos, fechas):
        m.fecha = fecha
    HistorialMovimiento.objects.bulk_update(movimientos, ['fecha'])

    return equipo[0], empresa
