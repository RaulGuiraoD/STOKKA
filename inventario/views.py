# 1. Library Imports
import json
import csv
import io
import logging
import re

# 2. Django Core & Imports Comunes
from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import models, transaction
from django.utils.text import slugify
from django.db.models import Max, Q
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.http import HttpResponse

# 3. Django Auth & Seguridad
from django.contrib.auth import authenticate, get_user_model, login, update_session_auth_hash, logout
from django.contrib.auth.decorators import login_required
from django.contrib.auth.hashers import check_password
from django.core.mail import send_mail, EmailMultiAlternatives
from django.utils.html import strip_tags
from django.template.loader import render_to_string
from django.contrib.sites.shortcuts import get_current_site
from django.core.paginator import Paginator

# 4.  Imports Locales
from .forms import EditarUsuarioAdminForm, ProductoForm, RegistroColaboradorForm, RegistroEmpresaForm, RegistroUsuarioNuevoForm, EditarEmpresaForm
from .models import Perfil, Producto, Usuario, HistorialMovimiento, Empresa, Membresia, TemaEmpresa, TokenVerificacionEmail, TokenRecuperacionPassword, CopiaSeguridad
from datetime import date, timedelta, datetime
from django.conf import settings as django_settings
from inventario.forms import validar_password_segura
from .demo import DEMO_EMAIL, DEMO_PASSWORD, crear_demo

User = get_user_model()


def linkedin_team_view(request):
    return render(request, 'registration/social_media/linkedin_team.html')

# ==============================================================================
# HELPERS Y DECORADORES
# ==============================================================================

def get_empresa_activa(request):
    """
    Devuelve el objeto Empresa que el usuario eligió en el selector.
    Verifica que el usuario realmente tiene membresía en esa empresa.
    Devuelve None si no hay empresa en sesión o si la membresía no existe.
    """
    empresa_id = request.session.get('empresa_activa_id')
    if not empresa_id:
        return None
    try:
        membresia = request.user.membresias.select_related('empresa').get(empresa_id=empresa_id)
        return membresia.empresa
    except Membresia.DoesNotExist:
        return None


def get_membresia_activa(request, empresa):
    """
    Devuelve el objeto Membresia del usuario en la empresa activa.
    Útil para leer el rol o es_fundador dentro de las vistas.
    """
    if not empresa:
        return None
    return request.user.get_membresia(empresa)


def admin_required(view_func):
    """
    Decorador: solo dueños y admins de la empresa activa pueden acceder.
    Si no hay empresa activa en sesión, lanza PermissionDenied.
    """
    def _wrapped(request, *args, **kwargs):
        if not request.user.is_authenticated:
            raise PermissionDenied
        empresa = get_empresa_activa(request)
        if empresa and request.user.es_admin_o_dueño_en(empresa):
            return view_func(request, *args, **kwargs)
        raise PermissionDenied
    return _wrapped


# ==============================================================================
# SELECTOR DE EMPRESA
# Primera pantalla tras el login si el usuario tiene más de una empresa.
# ==============================================================================

@login_required
def seleccionar_empresa(request):
    membresias = request.user.membresias.select_related('empresa').all()
    total = membresias.count()

    # Sin ninguna empresa registrada
    if total == 0:
        messages.error(request, "Tu cuenta no tiene ninguna empresa registrada. Regístrala primero.")
        return render(request, 'registration/seleccionar_empresa.html', {
            'membresias': membresias,
            'sin_empresas': True,
        })

    # Una sola empresa: entramos directo sin mostrar selector
    if total == 1:
        request.session['empresa_activa_id'] = membresias.first().empresa.id
        return redirect('index')

    # Varias empresas: mostramos el selector
    if request.method == 'POST':
        empresa_id = request.POST.get('empresa_id', '').strip()
        if empresa_id and membresias.filter(empresa_id=empresa_id).exists():
            request.session['empresa_activa_id'] = int(empresa_id)
            return redirect('index')
        messages.error(request, "Empresa no válida. Selecciona una de la lista.")

    return render(request, 'registration/seleccionar_empresa.html', {'membresias': membresias})


# ==============================================================================
# PANTALLA DE BIENVENIDA AL REGISTRO
# Solo muestra dos botones: registrar usuario / registrar empresa
# ==============================================================================
def registro_bienvenida_view(request):
    if request.user.is_authenticated:
        return redirect('seleccionar_empresa')
    return render(request, 'registration/registro_bienvenida.html')


# ==============================================================================
# REGISTRAR USUARIO
# Crea la cuenta. No crea empresa ni membresía.
# Al terminar redirige a registro_empresa con el email en sesión.
# ==============================================================================
def registro_usuario_view(request):
    if request.user.is_authenticated:
        return redirect('seleccionar_empresa')

    # Aviso si el email no está configurado — bloquea el registro
    email_sin_configurar = (
        not getattr(django_settings, 'EMAIL_HOST_USER', '') or
        not getattr(django_settings, 'EMAIL_HOST_PASSWORD', '')
    )

    if request.method == 'POST':
        if email_sin_configurar:
            messages.error(
                request,
                "El sistema de email no está configurado. "
                "El administrador debe añadir las credenciales SMTP en el archivo .env "
                "antes de que los usuarios puedan registrarse."
            )
            return render(request, 'registration/registro_usuario.html', {
                'form': RegistroUsuarioNuevoForm(),
                'email_sin_configurar': True,
            })

        form = RegistroUsuarioNuevoForm(request.POST)
        if form.is_valid():
            email      = form.cleaned_data['email']
            first_name = form.cleaned_data['first_name']
            last_name  = form.cleaned_data.get('last_name', '')
            password   = form.cleaned_data['password']

            try:
                with transaction.atomic():
                    nuevo_usuario = User.objects.create_user(
                        username=email,
                        email=email,
                        password=password,
                        first_name=first_name,
                        last_name=last_name,
                        email_verificado=False,
                        is_active=False,          
                    )
                    Perfil.objects.create(user=nuevo_usuario)
                    token_obj = TokenVerificacionEmail.objects.create(usuario=nuevo_usuario)

                email_enviado = _enviar_email_verificacion(request, nuevo_usuario, token_obj)

                if email_enviado:
                    messages.success(
                        request,
                        f"¡Cuenta creada! Hemos enviado un enlace de confirmación a {email}. "
                        f"Debes confirmarlo antes de continuar. Revisa también la carpeta de spam."
                    )
                else:
                    messages.warning(
                        request,
                        f"Cuenta creada, pero no pudimos enviar el email a {email}. "
                        f"Ve al login e introduce tu correo para solicitar el reenvío."
                    )

                request.session['email_registro'] = email
                return redirect('registro_empresa')

            except Exception as e:
                messages.error(request, f"Error al crear el usuario: {e}")
    else:
        form = RegistroUsuarioNuevoForm()

    return render(request, 'registration/registro_usuario.html', {
        'form': form,
        'email_sin_configurar': email_sin_configurar,
    })


# ==============================================================================
# REGISTRAR EMPRESA
# Detecta al usuario por email. Crea Empresa + Membresía como fundador/dueño.
# Funciona tanto para usuarios nuevos (viene del paso 1) como para usuarios
# ya existentes que quieren añadir una segunda empresa.
# ==============================================================================
def registro_empresa_view(request):
    email_previo = request.session.get('email_registro', '')

    if request.method == 'POST':
        form = RegistroEmpresaForm(request.POST)
        if form.is_valid():
            email_usuario  = form.cleaned_data['email_usuario']
            nombre_empresa = form.cleaned_data['nombre_empresa']
            cif            = form.cleaned_data.get('cif', '')
            telefono       = form.cleaned_data.get('telefono', '')

            try:
                usuario = User.objects.get(email=email_usuario)
            except User.DoesNotExist:
                messages.error(request, "No se encontró ninguna cuenta con ese email.")
                return render(request, 'registration/registro_empresa.html', {'form': form})

            # ── VERIFICACIÓN ANTES DE CREAR NADA ──────────────────────────
            if not usuario.is_active or not usuario.email_verificado:
                messages.warning(
                    request,
                    f"La cuenta de {email_usuario} aún no ha sido verificada. "
                    f"Revisa tu bandeja de entrada (y la carpeta de spam). "
                    f"Una vez confirmes el email, vuelve a este paso."
                )
                return render(request, 'registration/registro_empresa.html', {
                    'form': form,
                    'email_pendiente': email_usuario,   # para el botón de reenvío
                })

            try:
                with transaction.atomic():
                    nueva_empresa = Empresa.objects.create(
                        nombre=nombre_empresa,
                        slug=slugify(nombre_empresa),
                        cif=cif,
                        telefono=telefono,
                        plan_activo=False,
                    )
                    Membresia.objects.create(
                        usuario=usuario,
                        empresa=nueva_empresa,
                        rol='dueño',
                        es_fundador=True,
                    )

                request.session.pop('email_registro', None)
                login(request, usuario)
                request.session['empresa_activa_id'] = nueva_empresa.id
                messages.success(
                    request,
                    f"Empresa '{nueva_empresa.nombre}' creada. Completa el pago para activarla."
                )
                return redirect('pasarela_pago')

            except Exception as e:
                messages.error(request, f"Error al crear la empresa: {e}")
    else:
        form = RegistroEmpresaForm(initial={'email_usuario': email_previo})

    return render(request, 'registration/registro_empresa.html', {'form': form})

# ==============================================================================
# HELPER PRIVADO — envía el email de verificación
# ==============================================================================
def _enviar_email_verificacion(request, usuario, token_obj):
    dominio   = request.get_host()
    protocolo = 'https' if request.is_secure() else 'http'
    enlace    = f"{protocolo}://{dominio}/verificar-email/{token_obj.token}/"

    context = {
        'nombre': usuario.first_name,
        'enlace': enlace,
    }
    html_content = render_to_string('emails/verificacion_registro.html', context)
    
    text_content = strip_tags(html_content)

    try:
        subject = "Confirma tu cuenta en Stokka"
        from_email = django_settings.DEFAULT_FROM_EMAIL
        to = usuario.email

        email = EmailMultiAlternatives(subject, text_content, from_email, [to])
        email.attach_alternative(html_content, "text/html")
        email.send()

        return True
    except Exception as e:
        logging.getLogger(__name__).error(f"Error enviando email de verificación a {usuario.email}: {e}")
        return False

# ==============================================================================
# VERIFICAR EMAIL
# ==============================================================================
def verificar_email_view(request, token):
    try:
        token_obj = TokenVerificacionEmail.objects.select_related('usuario').get(token=token)
    except TokenVerificacionEmail.DoesNotExist:
        messages.error(request, "Enlace de verificación inválido.")
        return render(request, 'registration/verificar_email_resultado.html', {'exito': False})

    if token_obj.usado:
        messages.error(request, "Este enlace ya fue usado. Inicia sesión normalmente.")
        return render(request, 'registration/verificar_email_resultado.html', {'exito': True, 'ya_usado': True})

    if token_obj.ha_expirado():
        messages.error(request, "El enlace ha caducado. Solicita uno nuevo.")
        return render(request, 'registration/verificar_email_resultado.html',
                      {'exito': False, 'expirado': True, 'email': token_obj.usuario.email})

    # Activamos el usuario
    usuario = token_obj.usuario
    usuario.is_active        = True
    usuario.email_verificado = True
    usuario.save(update_fields=['is_active', 'email_verificado'])

    token_obj.usado = True
    token_obj.save(update_fields=['usado'])

    messages.success(request, "¡Email confirmado! Ya puedes registrar tu empresa.")
    return render(request, 'registration/verificar_email_resultado.html', {'exito': True})


# ==============================================================================
# REENVIAR VERIFICACIÓN
# ==============================================================================
def reenviar_verificacion_view(request):
    if request.method == 'POST':
        email = request.POST.get('email', '').strip()
        try:
            usuario = User.objects.get(email=email, is_active=False, email_verificado=False)
            token_obj, _ = TokenVerificacionEmail.objects.get_or_create(usuario=usuario)
            if token_obj.usado or token_obj.ha_expirado():
                token_obj.delete()
                token_obj = TokenVerificacionEmail.objects.create(usuario=usuario)
            _enviar_email_verificacion(request, usuario, token_obj)
            messages.success(request, "Correo reenviado. Revisa tu bandeja de entrada.")
        except User.DoesNotExist:
            messages.success(request, "Si el correo existe y no está verificado, recibirás un nuevo enlace.")
    return redirect('login')


# ==============================================================================
# OLVIDÉ MI CONTRASEÑA — pedir email
# ==============================================================================
def olvide_password_view(request):
    if request.method == 'POST':
        email = request.POST.get('email', '').strip()
        enviado = False

        try:
            usuario   = User.objects.get(email=email, is_active=True)
            token_obj = TokenRecuperacionPassword.objects.create(usuario=usuario)
            dominio   = request.get_host()
            protocolo = 'https' if request.is_secure() else 'http'
            enlace    = f"{protocolo}://{dominio}/recuperar-password/{token_obj.token}/"

            context = {
                'nombre': usuario.first_name,
                'enlace': enlace,
            }
            html_content = render_to_string('emails/recuperar_password.html', context)
            text_content = strip_tags(html_content)

            try:
                msg = EmailMultiAlternatives(
                    subject="Restablecer contraseña — Stokka",
                    body=text_content,
                    from_email=django_settings.DEFAULT_FROM_EMAIL,
                    to=[usuario.email],
                )
                msg.attach_alternative(html_content, "text/html")
                msg.send()
                enviado = True
            except Exception as smtp_error:
                import logging
                logging.getLogger(__name__).error(
                    f"Error SMTP enviando recuperación a {email}: {smtp_error}"
                )

        except User.DoesNotExist:
            pass

        if enviado:
            messages.success(request,
                f"Hemos enviado las instrucciones a {email}. "
                f"Revisa también la carpeta de spam. El enlace caduca en 2 horas."
            )
        else:
            messages.warning(request,
                "No pudimos enviar el correo en este momento. "
                "Comprueba que el email es correcto o inténtalo más tarde."
            )

        return redirect('olvide_password')

    return render(request, 'registration/olvide_password.html')

# ==============================================================================
# OLVIDÉ MI CONTRASEÑA — paso 2: formulario nueva contraseña
# ==============================================================================
def resetear_password_view(request, token):
    try:
        token_obj = TokenRecuperacionPassword.objects.select_related('usuario').get(
            token=token, usado=False
        )
    except TokenRecuperacionPassword.DoesNotExist:
        messages.error(request, "Enlace inválido o ya utilizado.")
        return render(request, 'registration/resetear_password.html', {'token_invalido': True})
 
    if token_obj.ha_expirado():
        messages.error(request, "El enlace ha caducado. Solicita uno nuevo.")
        return render(request, 'registration/resetear_password.html', {'token_invalido': True})
 
    if request.method == 'POST':
        password1 = request.POST.get('password1', '')
        password2 = request.POST.get('password2', '')
 
        # Validación de requisitos
        from inventario.forms import validar_password_segura
        errores = validar_password_segura(password1)
        if errores:
            messages.error(
                request,
                f"La contraseña debe contener: {', '.join(errores)}."
            )
            return render(request, 'registration/resetear_password.html', {'token': token})
 
        if password1 != password2:
            messages.error(request, "Las contraseñas no coinciden.")
            return render(request, 'registration/resetear_password.html', {'token': token})
 
        usuario = token_obj.usuario
 
        if check_password(password1, usuario.password):
            messages.error(request, "La nueva contraseña no puede ser igual a la anterior.")
            return render(request, 'registration/resetear_password.html', {'token': token})
 
        usuario.set_password(password1)
        usuario.save()
 
        token_obj.usado = True
        token_obj.save(update_fields=['usado'])
 
        messages.success(request, "¡Contraseña actualizada! Ya puedes iniciar sesión.")
        return redirect('login')
 
    return render(request, 'registration/resetear_password.html', {'token': token})


# ==============================================================================
# LOGIN / LOGOUT / REGISTRO
# ==============================================================================

def login_view(request):
    if request.user.is_authenticated:
        return redirect('seleccionar_empresa')

    if request.method == 'POST':
        email_ingresado    = request.POST.get('username', '').strip()
        password_ingresado = request.POST.get('password', '')

        if not email_ingresado or not password_ingresado:
            messages.error(request, "Introduce tu correo y contraseña.")
            return render(request, 'registration/login.html')

        # Usuario de prueba: es público, así que cada entrada recibe su propia empresa
        if email_ingresado.lower() == DEMO_EMAIL:
            if password_ingresado != DEMO_PASSWORD:
                messages.error(request, "La contraseña introducida es incorrecta.")
                return redirect('demo')
            user, empresa = crear_demo()
            login(request, user, backend='django.contrib.auth.backends.ModelBackend')
            request.session.set_expiry(0)
            request.session['empresa_activa_id'] = empresa.id
            return redirect('index')

        try:
            user_obj = User.objects.get(email=email_ingresado)
            # Primero comprobamos email verificado, antes de authenticate
            if not user_obj.email_verificado:
                messages.warning(request, "Debes confirmar tu email antes de entrar. Revisa tu bandeja de entrada.")
                return render(request, 'registration/login.html', {
                    'email_pendiente': email_ingresado
                })
            user     = authenticate(request, username=user_obj.username, password=password_ingresado)

            if user is not None:
                login(request, user)

                if request.POST.get('recordar'):
                    request.session.set_expiry(1209600)
                else:
                    request.session.set_expiry(0)

                nombre_mostrar = user.first_name if user.first_name else user.email
                messages.success(request, f"¡Hola de nuevo, {nombre_mostrar}! Bienvenido/a a Stokka.")
                return redirect('seleccionar_empresa')
            else:
                messages.error(request, "La contraseña introducida es incorrecta.")

        except User.DoesNotExist:
            messages.error(request, "Este correo electrónico no está registrado en el sistema.")

        return render(request, 'registration/login.html')

    return render(request, 'registration/login.html')

def demo_view(request):
    """El mismo login, con el usuario de prueba ya escrito: solo hay que confirmar."""
    if request.user.is_authenticated:
        return redirect('seleccionar_empresa')
    return render(request, 'registration/login.html', {
        'modo_demo':     True,
        'demo_email':    DEMO_EMAIL,
        'demo_password': DEMO_PASSWORD,
    })


def logout_view(request):
    # Limpiamos también la empresa activa de la sesión
    request.session.pop('empresa_activa_id', None)
    logout(request)
    return redirect('login')


def registro_view(request):
    if request.method == 'POST':
        form = RegistroUsuarioNuevoForm(request.POST)
        if form.is_valid():
            nombre        = form.cleaned_data['first_name']
            email         = form.cleaned_data['email']
            password      = form.cleaned_data['password']
            nombre_empresa = form.cleaned_data['nombre_empresa']

            try:
                with transaction.atomic():
                    # 1. Crear empresa
                    nueva_empresa = Empresa.objects.create(
                        nombre=nombre_empresa,
                        slug=slugify(nombre_empresa),
                        plan_activo=False
                    )

                    # 2. Crear usuario — username = email (invisible para el usuario)
                    nuevo_usuario = User.objects.create_user(
                        username=email,
                        email=email,
                        password=password,
                        first_name=nombre,
                        is_staff=True,
                        is_superuser=True,
                    )

                    # 3. Crear membresía como fundador y dueño
                    Membresia.objects.create(
                        usuario=nuevo_usuario,
                        empresa=nueva_empresa,
                        rol='dueño',
                        es_fundador=True
                    )

                    # 4. Crear perfil
                    Perfil.objects.create(user=nuevo_usuario)

                    # 5. Login + empresa activa en sesión
                    login(request, nuevo_usuario)
                    request.session['empresa_activa_id'] = nueva_empresa.id
                    return redirect('pasarela_pago')

            except Exception as e:
                return render(request, 'registration/registro.html', {
                    'form': form,
                    'error': f'Error en el registro: {e}'
                })
        # Si el form no es válido, lo devolvemos con los errores
        return render(request, 'registration/registro.html', {'form': form})

    form = RegistroUsuarioNuevoForm()
    return render(request, 'registration/registro.html', {'form': form})


# ==============================================================================
# PASARELA DE PAGO (ficticia)
# ==============================================================================

@login_required
def pasarela_pago_view(request):
    empresa = get_empresa_activa(request)
    if not empresa:
        return redirect('seleccionar_empresa')

    if empresa.plan_activo:
        return redirect('index')

    if request.method == 'POST':
        empresa.plan_activo   = True
        empresa.renovacion_automatica = True
        # Suscripción mensual ficticia: vence en 30 días
        empresa.fecha_vencimiento = date.today() + timedelta(days=30)
        empresa.fecha_desactivacion_programada = None
        empresa.save(update_fields=[
            'plan_activo', 'renovacion_automatica',
            'fecha_vencimiento', 'fecha_desactivacion_programada'
        ])
        messages.success(request, f"¡Pago confirmado! '{empresa.nombre}' activada hasta el {empresa.fecha_vencimiento.strftime('%d/%m/%Y')}.")
        return redirect('index')

    return render(request, 'registration/pago_ficticio.html', {'empresa': empresa})

def cancelar_pago_view(request):
    request.session.pop('empresa_activa_id', None)
    logout(request)
    return redirect('registro')


# ==============================================================================
# INDEX
# ==============================================================================

@login_required
def index(request):
    empresa = get_empresa_activa(request)
    if not empresa:
        return redirect('seleccionar_empresa')

    membresia = get_membresia_activa(request, empresa)
    productos = Producto.objects.filter(empresa=empresa)

    criticos_cont = aviso_cont = ok_cont = 0
    uds_criticas = uds_aviso = uds_ok = stock_total = 0

    for p in productos:
        stock_total += p.stock_actual
        if p.stock_actual <= p.umbrales_rojo:
            criticos_cont += 1
            uds_criticas += p.stock_actual
        elif p.stock_actual <= p.umbrales_amarillo:
            aviso_cont += 1
            uds_aviso += p.stock_actual
        else:
            ok_cont += 1
            uds_ok += p.stock_actual

    top_5            = productos.order_by('-stock_actual')[:5]
    ultimos_productos = productos.order_by('-fecha_registro')[:5]
    sin_ref          = productos.filter(Q(referencia__isnull=True) | Q(referencia='')).count()
    nuevos_7d        = productos.filter(fecha_registro__gte=timezone.now() - timezone.timedelta(days=7)).count()

    es_jefe = request.user.es_admin_o_dueño_en(empresa)
    # Total empleados solo de esta empresa
    total_empleados = Membresia.objects.filter(empresa=empresa, rol='empleado').count() if es_jefe else 0

    context = {
        'empresa': empresa,
        'membresia': membresia,
        'semaforo_data':    [criticos_cont, aviso_cont, ok_cont],
        'balance_data':     [uds_criticas, uds_aviso, uds_ok],
        'nombres_top_json': json.dumps([p.nombre for p in top_5]),
        'valores_top_json': json.dumps([p.stock_actual for p in top_5]),
        'stock_total':      stock_total,
        'sin_ref':          sin_ref,
        'nuevos_7d':        nuevos_7d,
        'ultimos_productos': ultimos_productos,
        'es_jefe':          es_jefe,
        'total_empleados':  total_empleados,
    }
    # GRAFICO PARA HISTORIAL (VISIBLE DUEÑO Y ADMINS)
    hoy = timezone.now().date()
    labels_grafico = []
    datos_grafico  = []

    for i in range(6, -1, -1):
        dia = hoy - timezone.timedelta(days=i)
        cantidad = HistorialMovimiento.objects.filter(
            empresa=empresa,
            fecha__date=dia
        ).count()
        labels_grafico.append(dia.strftime('%d %b'))
        datos_grafico.append(cantidad)

    context['labels_grafico_json'] = json.dumps(labels_grafico)
    context['datos_grafico_json']  = json.dumps(datos_grafico)

    return render(request, 'stokka/pages/index.html', context)


# ==============================================================================
# BUSCADOR GLOBAL
# ==============================================================================

@login_required
def buscador_global(request):
    query = request.GET.get('q', '').strip()
    empresa = get_empresa_activa(request)

    if not query:
        return redirect(request.META.get('HTTP_REFERER', 'index'))

    if not empresa:
        return redirect('seleccionar_empresa')

    if Producto.objects.filter(
        Q(empresa=empresa) &
        (Q(nombre__icontains=query) | Q(referencia__icontains=query))
    ).exists():
        return redirect(f'/inventario/?q={query}')

    if request.user.es_admin_o_dueño_en(empresa):
        # Buscamos usuarios que tengan membresía en esta empresa
        usuarios_empresa = Membresia.objects.filter(empresa=empresa).values_list('usuario_id', flat=True)
        if User.objects.filter(
            Q(id__in=usuarios_empresa) &
            (Q(first_name__icontains=query) | Q(email__icontains=query))
        ).exists():
            return redirect(f'/gestion-usuarios/?q={query}')

    messages.error(request, f"No se encontraron resultados para '{query}'.")
    return redirect(request.META.get('HTTP_REFERER', 'index'))


# ==============================================================================
# GESTIÓN DE USUARIOS
# ==============================================================================

@login_required
@admin_required
def gestion_usuarios(request):
    empresa = get_empresa_activa(request)
    if not empresa:
        return redirect('seleccionar_empresa')

    membresia_activa = get_membresia_activa(request, empresa)
    query = request.GET.get('q')

    # Usuarios de esta empresa a través de sus membresías
    membresias_empresa = Membresia.objects.filter(empresa=empresa).select_related('usuario').order_by('id')

    if query:
        membresias_empresa = membresias_empresa.filter(
            Q(usuario__first_name__icontains=query) |
            Q(usuario__email__icontains=query)
        )

    if request.method == 'POST':
        # Pasamos la empresa activa al form para filtrar roles según permisos
        request.user._empresa_activa = empresa
        form = RegistroColaboradorForm(request.POST, user_request=request.user)

        if form.is_valid():
            email     = form.cleaned_data['email']
            password  = form.cleaned_data['password']
            first_name = form.cleaned_data['first_name']
            rol       = form.cleaned_data['rol']

            try:
                with transaction.atomic():
                    nuevo_usuario = User.objects.create_user(
                        username=email,
                        email=email,
                        password=password,
                        first_name=first_name,
                        is_active=False,              
                        email_verificado=False,       
                    )
                    Membresia.objects.create(
                        usuario=nuevo_usuario,
                        empresa=empresa,
                        rol=rol,
                        es_fundador=False
                    )
                    Perfil.objects.get_or_create(user=nuevo_usuario)
                    token_obj = TokenVerificacionEmail.objects.create(usuario=nuevo_usuario)
                _enviar_email_verificacion(request, nuevo_usuario, token_obj)  
                messages.success(request, f"Usuario {first_name} creado. Se le ha enviado un email de verificación.")
            except Exception as e:
                messages.error(request, f"Error al crear el usuario: {e}", extra_tags='open_add_modal')

            return redirect('gestion_usuarios')

        else:
            for field, errors in form.errors.items():
                for error in errors:
                    label = form.fields[field].label if field != '__all__' else ''
                    messages.error(request, f"{label}: {error}".strip(': '), extra_tags='open_add_modal')
            return redirect('gestion_usuarios')

    else:
        request.user._empresa_activa = empresa
        form = RegistroColaboradorForm(user_request=request.user)

    return render(request, 'stokka/pages/gestion_usuarios.html', {
        'membresias': membresias_empresa,  
        'form': form,
        'empresa': empresa,
        'membresia_activa': membresia_activa,
    })


# ==============================================================================
# EDITAR USUARIO (desde gestión de usuarios)
# ==============================================================================

@login_required
@admin_required
def editar_usuario_admin(request, user_id):
    empresa = get_empresa_activa(request)
    if not empresa:
        return redirect('seleccionar_empresa')

    membresia_editada = get_object_or_404(Membresia, usuario_id=user_id, empresa=empresa)
    usuario_a_editar  = membresia_editada.usuario
    es_ajax           = request.headers.get('x-requested-with') == 'XMLHttpRequest'

    # ── REGLAS DE ACCESO ──────────────────────────────────────────────────────
    # El dueño solo puede editarse a sí mismo desde esta sección.
    # Un admin solo puede editar empleados.
    # Nadie puede editar al fundador excepto él mismo.

    if membresia_editada.es_fundador and request.user != usuario_a_editar:
        messages.error(request, "El fundador de la empresa solo puede editarse a sí mismo.")
        return redirect('gestion_usuarios')

    if membresia_editada.rol == 'dueño' and request.user != usuario_a_editar:
        messages.error(request, "No tienes permisos para editar al Dueño.")
        return redirect('gestion_usuarios')

    if not request.user.es_dueño_en(empresa) and membresia_editada.rol != 'empleado':
        messages.error(request, "Los administradores solo pueden editar empleados.")
        return redirect('gestion_usuarios')

    # ── PROCESAMIENTO 
    if request.method == 'POST':
        form = EditarUsuarioAdminForm(
            request.POST,
            instance=usuario_a_editar,
            user_request=request.user,
            empresa_activa=empresa
        )

        if form.is_valid():
            usuario     = form.save(commit=False)
            nueva_clave = form.cleaned_data.get('password')

            if nueva_clave:
                usuario.set_password(nueva_clave)
                if usuario.pk == request.user.pk:
                    update_session_auth_hash(request, usuario)

            usuario.save()

            # El rol se guarda en Membresia, nunca en Usuario
            nuevo_rol = form.cleaned_data.get('rol')
            if nuevo_rol and not membresia_editada.es_fundador:
                membresia_editada.rol = nuevo_rol
                membresia_editada.save()

            messages.success(request, f"Usuario {usuario.first_name} actualizado con éxito.")
            return redirect('gestion_usuarios')

        else:
            for field, errors in form.errors.items():
                for error in errors:
                    messages.error(
                        request, error,
                        extra_tags=f'open_admin_edit_modal_{usuario_a_editar.id}'
                    )
            return redirect('gestion_usuarios')

    else:
        form = EditarUsuarioAdminForm(
            instance=usuario_a_editar,
            user_request=request.user,
            empresa_activa=empresa
        )

    return render(request, 'stokka/modales/editar_usuario_admin.html', {
        'form':              form,
        'usuario_editado':   usuario_a_editar,
        'membresia_editada': membresia_editada,
    })


# ==============================================================================
# ELIMINAR USUARIO
# Elimina la membresía, no el usuario global.
# Si el usuario no tiene más membresías, se elimina también el usuario.
# ==============================================================================

@login_required
@admin_required
def eliminar_usuario(request, user_id):
    empresa = get_empresa_activa(request)
    if not empresa:
        return redirect('seleccionar_empresa')

    membresia = get_object_or_404(Membresia, usuario_id=user_id, empresa=empresa)
    usuario_a_eliminar = membresia.usuario

    # El fundador es inmortal en su empresa
    if membresia.es_fundador:
        messages.error(request, "El Fundador de la empresa no puede ser eliminado.")
        return redirect('gestion_usuarios')

    # No auto-eliminación
    if request.user.pk == usuario_a_eliminar.pk:
        messages.error(request, "No puedes eliminarte a ti mismo.")
        return redirect('gestion_usuarios')

    # Solo el fundador puede eliminar a otros dueños
    if membresia.rol == 'dueño' and not request.user.es_fundador_de(empresa):
        messages.error(request, "Solo el Fundador puede eliminar a otros Dueños.")
        return redirect('gestion_usuarios')

    # Solo un dueño puede eliminar admins
    if membresia.rol == 'admin' and not request.user.es_dueño_en(empresa):
        messages.error(request, "Permisos insuficientes para eliminar administradores.")
        return redirect('gestion_usuarios')

    # Eliminamos la membresía
    membresia.delete()

    # Si el usuario ya no pertenece a ninguna empresa, eliminamos también su cuenta
    if not usuario_a_eliminar.membresias.exists():
        usuario_a_eliminar.delete()
        messages.success(request, "Usuario eliminado completamente.")
    else:
        messages.success(request, "Usuario eliminado de esta empresa.")

    return redirect('gestion_usuarios')

# ==============================================================================
# EMPRESA
# ==============================================================================

def dueño_required(view_func):
    """Solo el dueño/fundador de la empresa activa puede acceder."""
    def _wrapped(request, *args, **kwargs):
        if not request.user.is_authenticated:
            raise PermissionDenied
        empresa = get_empresa_activa(request)
        if empresa and request.user.es_dueño_en(empresa):
            return view_func(request, *args, **kwargs)
        raise PermissionDenied
    return _wrapped


@login_required
@dueño_required
def empresa_view(request):
    empresa   = get_empresa_activa(request)
    membresia = get_membresia_activa(request, empresa)

    total_usuarios    = Membresia.objects.filter(empresa=empresa).count()
    total_productos   = Producto.objects.filter(empresa=empresa).count()
    total_movimientos = HistorialMovimiento.objects.filter(empresa=empresa).count()
    otras_membresias  = request.user.membresias.select_related('empresa').exclude(empresa=empresa)
    tema, _           = TemaEmpresa.objects.get_or_create(empresa=empresa)

    if request.method == 'POST':
        accion = request.POST.get('accion')

        if accion == 'guardar_datos':
            form = EditarEmpresaForm(request.POST, instance=empresa)
            if form.is_valid():
                e      = form.save(commit=False)
                e.slug = slugify(e.nombre)
                e.save()
                messages.success(request, "Datos de la empresa actualizados.")
                return redirect('empresa')
            for field, errors in form.errors.items():
                for error in errors:
                    messages.error(request, error)

        elif accion == 'guardar_tema':
            tema.verde_stokka     = request.POST.get('verde_stokka', tema.verde_stokka)
            tema.verde_secundario = request.POST.get('verde_secundario', tema.verde_secundario)
            tema.rojo_alerta      = request.POST.get('rojo_alerta', tema.rojo_alerta)
            tema.amarillo_alerta  = request.POST.get('amarillo_alerta', tema.amarillo_alerta)
            tema.save()
            messages.success(request, "Colores actualizados.")
            return redirect('empresa')

        elif accion == 'restablecer_tema':
            tema.verde_stokka     = '#003D00'
            tema.verde_secundario = '#1CA300'
            tema.rojo_alerta      = '#C10D00'
            tema.amarillo_alerta  = '#F5C907'
            tema.save()
            messages.success(request, "Colores restablecidos.")
            return redirect('empresa')

        elif accion == 'toggle_renovacion':
            empresa.renovacion_automatica = not empresa.renovacion_automatica
            empresa.save(update_fields=['renovacion_automatica'])
            estado = "activada" if empresa.renovacion_automatica else "desactivada"
            messages.success(request, f"Renovación automática {estado}.")
            return redirect('empresa')

        else:
            form = EditarEmpresaForm(instance=empresa)
    else:
        form = EditarEmpresaForm(instance=empresa)

    # Calcular días restantes si hay fecha de vencimiento
    dias_restantes = None
    if empresa.fecha_vencimiento:
        delta = empresa.fecha_vencimiento - date.today()
        dias_restantes = max(delta.days, 0)

    return render(request, 'stokka/pages/empresa.html', {
        'form':              form,
        'empresa':           empresa,
        'membresia':         membresia,
        'total_usuarios':    total_usuarios,
        'total_productos':   total_productos,
        'total_movimientos': total_movimientos,
        'otras_membresias':  otras_membresias,
        'tema':              tema,
        'dias_restantes':    dias_restantes,
        'hoy':               date.today(),
    })

@login_required
@dueño_required
def desactivar_empresa_ahora(request):
    """Desactiva la empresa inmediatamente."""
    if request.method == 'POST':
        empresa = get_empresa_activa(request)
        empresa.plan_activo   = False
        empresa.renovacion_automatica = False
        empresa.fecha_desactivacion_programada = None
        empresa.save(update_fields=['plan_activo', 'renovacion_automatica', 'fecha_desactivacion_programada'])

        # Limpiamos la sesión — el usuario tendrá que "pagar" de nuevo para entrar
        request.session.pop('empresa_activa_id', None)
        messages.warning(request, f"La empresa '{empresa.nombre}' ha sido desactivada.")

        # Si tiene más empresas activas, al selector; si no, al registro
        otras = request.user.membresias.exclude(empresa=empresa).filter(empresa__plan_activo=True)
        if otras.exists():
            return redirect('seleccionar_empresa')
        return redirect('registro_empresa')

    return redirect('empresa')


@login_required
@dueño_required
def desactivar_empresa_fecha(request):
    """Programa la desactivación para una fecha concreta."""
    if request.method == 'POST':
        empresa = get_empresa_activa(request)
        fecha_str = request.POST.get('fecha_desactivacion', '')

        try:
            fecha = date.fromisoformat(fecha_str)
            if fecha <= date.today():
                messages.error(request, "La fecha debe ser posterior a hoy.")
                return redirect('empresa')

            empresa.fecha_desactivacion_programada = fecha
            empresa.renovacion_automatica = False
            empresa.save(update_fields=['fecha_desactivacion_programada', 'renovacion_automatica'])
            messages.success(request, f"La empresa se desactivará el {fecha.strftime('%d/%m/%Y')}.")

        except ValueError:
            messages.error(request, "Fecha inválida.")

    return redirect('empresa')


@login_required
@dueño_required
def cancelar_desactivacion(request):
    """Cancela una desactivación programada y reactiva la renovación automática."""
    if request.method == 'POST':
        empresa = get_empresa_activa(request)
        empresa.fecha_desactivacion_programada = None
        empresa.renovacion_automatica = True
        empresa.save(update_fields=['fecha_desactivacion_programada', 'renovacion_automatica'])
        messages.success(request, "Desactivación programada cancelada. Renovación automática reactivada.")
    return redirect('empresa')


@login_required
@dueño_required  
def reactivar_empresa(request):
    """Redirige a la pasarela de pago para reactivar una empresa inactiva."""
    empresa = get_empresa_activa(request)
    if not empresa:
        # Si venimos desde el selector sin empresa activa en sesión,
        # necesitamos poner la empresa en sesión antes de pagar
        empresa_id = request.POST.get('empresa_id')
        if empresa_id:
            request.session['empresa_activa_id'] = int(empresa_id)
    return redirect('pasarela_pago')

@login_required
@dueño_required
def eliminar_empresa(request):
    empresa = get_empresa_activa(request)
    
    if request.method == 'POST':
        confirmacion = request.POST.get('confirmacion', '').strip()

        # Validación de seguridad extra en el servidor
        if confirmacion != empresa.nombre:
            messages.error(request, "El nombre introducido no coincide.")
            return redirect('empresa')

        nombre_borrado = empresa.nombre
        
        # 1. Quitamos la empresa de la sesión antes de borrarla
        request.session.pop('empresa_activa_id', None)
        
        # 2. Borramos la empresa
        empresa.delete()

        messages.success(request, f"La empresa '{nombre_borrado}' ha sido eliminada.")

        # 3. Comprobamos si al usuario le quedan otras membresías en otras empresas
        if request.user.membresias.exists():
            return redirect('seleccionar_empresa')
        
        return redirect('registro_empresa')

    return redirect('empresa')

# ==============================================================================
# PERFIL
# ==============================================================================

@login_required
def perfil_view(request):
    perfil, _ = Perfil.objects.get_or_create(user=request.user)
    empresa   = get_empresa_activa(request)
    membresia = get_membresia_activa(request, empresa)
    return render(request, 'stokka/pages/perfil.html', {
        'perfil': perfil,
        'empresa': empresa,
        'membresia': membresia,
    })


@login_required
def editar_perfil_view(request):
    perfil = request.user.perfil
    if request.method == 'POST':
        nombre          = request.POST.get('nombre')
        apellido        = request.POST.get('apellido')
        email           = request.POST.get('email')
        telefono        = request.POST.get('telefono')
        fecha_nacimiento        = request.POST.get('fecha_nacimiento')
        password        = request.POST.get('password')
        confirm_password = request.POST.get('confirm_password')

        if not nombre:
            messages.error(request, "El nombre es obligatorio.", extra_tags='open_edit_modal')
            return redirect('perfil')

        if not email:
            messages.error(request, "El correo electrónico es obligatorio.", extra_tags='open_edit_modal')
            return redirect('perfil')

        if User.objects.filter(email=email).exclude(pk=request.user.pk).exists():
            messages.error(request, "Este email ya está en uso.", extra_tags='open_edit_modal')
            return redirect('perfil')

        if not re.match(r'^[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}$', email):
            messages.error(request, "Introduce un correo electrónico válido.", extra_tags='open_edit_modal')
            return redirect('perfil')

        if password:
            from inventario.forms import validar_password_segura
            errores = validar_password_segura(password)
            if errores:
                messages.error(
                    request,
                    f"La contraseña debe contener: {', '.join(errores)}.",
                    extra_tags='open_edit_modal'
                )
                return redirect('perfil')
            if check_password(password, request.user.password):
                messages.error(request, "La nueva contraseña debe ser diferente.", extra_tags='open_edit_modal')
                return redirect('perfil')
            if password != confirm_password:
                messages.error(request, "Las contraseñas no coinciden.", extra_tags='open_edit_modal')
                return redirect('perfil')
            request.user.set_password(password)
        
        if fecha_nacimiento and fecha_nacimiento.strip():
            try:
                fecha_obj = datetime.strptime(fecha_nacimiento, '%Y-%m-%d').date()
                
                if fecha_obj.year < 1900 or fecha_obj > date.today():
                    messages.error(request, "Por favor, introduce una fecha coherente.", extra_tags='open_edit_modal')
                    return redirect('perfil')
                    
                perfil.fecha_nacimiento = fecha_obj 
                
            except ValueError:
                messages.error(request, "Formato de fecha incorrecto.", extra_tags='open_edit_modal')
                return redirect('perfil')
        else:
            perfil.fecha_nacimiento = None


        request.user.first_name = nombre
        request.user.last_name  = apellido
        request.user.email      = email
        request.user.username   = email
        perfil.telefono = telefono
        if fecha_nacimiento and fecha_nacimiento.strip():
            perfil.fecha_nacimiento = fecha_nacimiento
        else:
            perfil.fecha_nacimiento = None

        request.user.save()
        perfil.save()

        if password:
            update_session_auth_hash(request, request.user)

        messages.success(request, "Perfil actualizado con éxito.")
        return redirect('perfil')

    return render(request, 'stokka/modales/editar_perfil.html', {'perfil': perfil})

@login_required
def guardar_preferencia_daltonismo(request):
    if request.method == 'POST':
        try:
            import json
            data = json.loads(request.body)
            tipo = data.get('tipo', 'normal')
            
            # Actualizamos el perfil del usuario autenticado
            perfil = request.user.perfil 
            perfil.daltonismo = tipo
            perfil.save()
            
            return JsonResponse({'ok': True})
        except Exception as e:
            return JsonResponse({'ok': False, 'error': str(e)}, status=400)
    return JsonResponse({'ok': False}, status=405)


@login_required
def guardar_preferencia_iconos(request):
    if request.method == 'POST':
        import json
        data = json.loads(request.body)
        visibles = data.get('visibles', True)
        perfil, _ = Perfil.objects.get_or_create(user=request.user)
        perfil.iconos_info = bool(visibles)
        perfil.save(update_fields=['iconos_info'])
        return JsonResponse({'ok': True})
    return JsonResponse({'ok': False}, status=400)

@login_required
def cambiar_foto(request):
    if request.method == 'POST' and request.FILES.get('foto'):
        perfil, _ = Perfil.objects.get_or_create(user=request.user)
        perfil.foto = request.FILES['foto']
        try:
            perfil.full_clean()
            perfil.save()
            messages.success(request, "Foto de perfil actualizada.")
        except ValidationError:
            messages.error(request, "La imagen es demasiado pesada (máximo 2MB).")
    return redirect('perfil')


@login_required
def eliminar_foto(request):
    if request.method == 'POST':
        perfil = request.user.perfil
        perfil.foto.delete()
        perfil.save()
    return redirect('perfil')


# ==============================================================================
# INVENTARIO
# ==============================================================================

@login_required
def inventario_view(request):
    empresa = get_empresa_activa(request)
    if not empresa:
        return redirect('seleccionar_empresa')

    # 1. CAPTURA DE PARÁMETROS GET (Filtros y Paginación)
    filtro = request.GET.get('filtro')
    query  = request.GET.get('q')
    stock_min = request.GET.get('stock_min')
    stock_max = request.GET.get('stock_max')
    page_number = request.GET.get('page', 1)

    # Base de QuerySet (Eficiente y perezosa)
    productos_qs = Producto.objects.filter(empresa=empresa).order_by('-fecha_registro')
    
    # Calculamos el máximo stock real de la empresa antes de filtrar para los Sliders
    max_stock_real = productos_qs.aggregate(Max('stock_actual'))['stock_actual__max'] or 0

    copia, _ = CopiaSeguridad.objects.get_or_create(
        empresa=empresa,
        defaults={'datos_json': []}
    )

    # 2. APLICACIÓN DE FILTROS EN BASE DE DATOS (SQL)
    if query:
        productos_qs = productos_qs.filter(
            Q(nombre__icontains=query) | Q(referencia__icontains=query)
        )

    if stock_min:
        productos_qs = productos_qs.filter(stock_actual__gte=int(stock_min))
    
    if stock_max:
        productos_qs = productos_qs.filter(stock_actual__lte=int(stock_max))

    # 3. FILTRO DE SEMÁFORO (Evaluación en memoria)
    if filtro == 'critico':
        productos_final = [p for p in productos_qs if p.semaforo == "critico"]
    elif filtro == 'aviso':
        productos_final = [p for p in productos_qs if p.semaforo == "aviso"]
    else:
        productos_final = productos_qs

    paginator = Paginator(productos_final, 50)

    try:
        productos_paginados = paginator.page(page_number)
    except Exception:
        productos_paginados = paginator.page(1)

    # Extraemos todos los productos que tengan factura adjunta 
    query_albaranes = request.GET.get('q_albaranes', '')

    # 2. Extraemos los productos con factura
    all_productos_con_factura = [p for p in productos_final if p.factura]
    
    # 3. Si hay búsqueda, filtramos en memoria por el nombre del producto
    if query_albaranes:
        all_productos_con_factura = [
            p for p in all_productos_con_factura 
            if query_albaranes.lower() in p.nombre.lower() or query_albaranes.lower() in (p.referencia or '').lower()
        ]

    # 4. Ordenamos alfabéticamente
    all_productos_con_factura.sort(key=lambda x: x.nombre.lower())

    # 5. Paginamos de 8 en 8
    page_albaranes_number = request.GET.get('page_albaranes', 1)
    paginator_albaranes = Paginator(all_productos_con_factura, 6)
    
    try:
        albaranes_paginados = paginator_albaranes.page(page_albaranes_number)
    except Exception:
        albaranes_paginados = paginator_albaranes.page(1)
    # ==========================================

    # 5. CONTEXTO ENVIADO AL TEMPLATE (Añadimos 'query_albaranes_actual')
    return render(request, 'stokka/pages/inventario.html', {
        'productos':          productos_paginados, 
        'albaranes_adjuntos': albaranes_paginados,
        'total_albaranes':    len(all_productos_con_factura),
        'query_albaranes_actual': query_albaranes, # <--- IMPORTANTE: Para mantener el texto en la barra
        'max_stock_real':     max_stock_real,
        'filtro_actual':      filtro,
        'query_actual':       query,
        'stock_min_actual':   stock_min or 0,
        'stock_max_actual':   stock_max or max_stock_real,
        'form_añadir':        ProductoForm(),
        'empresa':            empresa,
        'copia':              copia,
    })

@login_required
def actualizar_stocks_ajax(request):
    empresa = get_empresa_activa(request)
    if not empresa:
        return JsonResponse({})
    productos = Producto.objects.filter(empresa=empresa)
    data = {p.id: {'stock': p.stock_actual, 'color': p.semaforo} for p in productos}
    return JsonResponse(data)


@login_required
def añadir_producto(request):
    empresa = get_empresa_activa(request)
    if not empresa:
        return redirect('seleccionar_empresa')

    if request.method == 'POST':
        form = ProductoForm(request.POST, request.FILES)
        if form.is_valid():
            nuevo_p = form.save(commit=False)
            nuevo_p.empresa = empresa
            nuevo_p.save()
            HistorialMovimiento.objects.create(
                producto_nombre=nuevo_p.nombre,
                producto_id=nuevo_p.id,
                producto_orden=nuevo_p.orden_empresa,
                usuario=request.user,
                empresa=empresa,
                tipo_accion='CREACION',
                cambio=nuevo_p.stock_actual,
                stock_resultante=nuevo_p.stock_actual
            )
            messages.success(request, "Producto añadido correctamente.")
            return redirect('inventario')
        else:
            return render(request, 'stokka/pages/inventario.html', {
                'productos':   Producto.objects.filter(empresa=empresa),
                'form_añadir': form,
            })
    return redirect('inventario')


@login_required
def eliminar_producto(request, pk):
    empresa  = get_empresa_activa(request)
    producto = get_object_or_404(Producto, pk=pk, empresa=empresa)
    if request.method == 'POST':
        HistorialMovimiento.objects.create(
            producto_nombre=producto.nombre,
            producto_id=producto.id,
            producto_orden=producto.orden_empresa,
            usuario=request.user,
            empresa=empresa,
            tipo_accion='ELIMINACION',
            cambio=0,
            stock_resultante=0,
            detalles="Eliminación individual"
        )
        producto.delete()
        messages.success(request, "Producto eliminado.")
        return redirect('inventario')
    return render(request, 'stokka/pages/comfirmar_eliminar.html', {'producto': producto})


@login_required
def eliminar_masivo(request):
    empresa = get_empresa_activa(request)
    if not empresa:
        return redirect('seleccionar_empresa')

    if request.method == 'POST':
        ids_list = request.POST.get('ids', '').split(',')
        productos = Producto.objects.filter(id__in=ids_list, empresa=empresa)
        cantidad  = productos.count()
        for p in productos:
            HistorialMovimiento.objects.create(
                producto_nombre=p.nombre,
                producto_id=p.id,
                producto_orden=p.orden_empresa,
                usuario=request.user,
                empresa=empresa,
                tipo_accion='ELIMINACION',
                cambio=0,
                stock_resultante=0,
                detalles="Eliminación masiva"
            )
        productos.delete()
        messages.success(request, f"Se han eliminado {cantidad} productos correctamente.")
    return redirect('inventario')


@login_required
def editar_producto(request, pk):
    empresa  = get_empresa_activa(request)
    producto = get_object_or_404(Producto, pk=pk, empresa=empresa)

    if request.method == 'POST':
        stock_inicial  = producto.stock_actual
        nombre_inicial = producto.nombre
        ref_inicial    = producto.referencia or "Sin referencia"
        aviso_inicial  = producto.umbrales_amarillo
        critico_inicial = producto.umbrales_rojo

        form = ProductoForm(request.POST, request.FILES, instance=producto)
        if form.is_valid():
            producto_editado = form.save()
            diferencia = producto_editado.stock_actual - stock_inicial

            cambios = []
            if nombre_inicial != producto_editado.nombre:
                cambios.append(f"Nombre: {nombre_inicial} → {producto_editado.nombre}")
            if ref_inicial != (producto_editado.referencia or "Sin referencia"):
                cambios.append(f"Ref: {ref_inicial} → {producto_editado.referencia}")
            if aviso_inicial != producto_editado.umbrales_amarillo or critico_inicial != producto_editado.umbrales_rojo:
                cambios.append(f"Umbrales: Aviso {aviso_inicial}→{producto_editado.umbrales_amarillo}, Crítico {critico_inicial}→{producto_editado.umbrales_rojo}")

            HistorialMovimiento.objects.create(
                producto_nombre=producto_editado.nombre,
                producto_id=producto_editado.id,
                producto_orden=producto_editado.orden_empresa,
                usuario=request.user,
                empresa=empresa,
                tipo_accion='MODAL_EDITAR',
                cambio=diferencia,
                stock_anterior=stock_inicial,
                stock_resultante=producto_editado.stock_actual,
                detalles="\n".join(cambios) if cambios else "Información general actualizada"
            )
            messages.success(request, f"Producto '{producto_editado.nombre}' actualizado.")
            return redirect('inventario')
        else:
            messages.error(request, "Error al actualizar el producto. Revisa los datos introducidos.")
            if request.headers.get('x-requested-with') == 'XMLHttpRequest':
                return render(request, 'stokka/modales/form_editar_parcial.html', {'form': form, 'producto': producto})
    else:
        form = ProductoForm(instance=producto)

    if request.headers.get('x-requested-with') == 'XMLHttpRequest':
        return render(request, 'stokka/modales/form_editar_parcial.html', {'form': form, 'producto': producto})

    return render(request, 'stokka/pages/inventario.html', {
        'form': form, 
        'titulo': 'Editar',
        'productos': Producto.objects.filter(empresa=empresa)
    })


@login_required
def aumentar_stock(request, pk):
    empresa  = get_empresa_activa(request)
    producto = get_object_or_404(Producto, pk=pk, empresa=empresa)
    if request.method == 'POST':
        producto.stock_actual += 1
        producto.save()
        if request.headers.get('x-requested-with') == 'XMLHttpRequest':
            return JsonResponse({'stock_actual': producto.stock_actual, 'semaforo': producto.semaforo})
    return redirect('inventario')


@login_required
def disminuir_stock(request, pk):
    empresa  = get_empresa_activa(request)
    producto = get_object_or_404(Producto, pk=pk, empresa=empresa)
    if request.method == 'POST':
        if producto.stock_actual > 0:
            producto.stock_actual -= 1
            producto.save()
        if request.headers.get('x-requested-with') == 'XMLHttpRequest':
            return JsonResponse({'stock_actual': producto.stock_actual, 'semaforo': producto.semaforo})
    return redirect('inventario')

@login_required
def importar_csv(request):
    empresa = get_empresa_activa(request)
    if not empresa:
        return redirect('seleccionar_empresa')

    if request.method != 'POST':
        return redirect('inventario')

    archivo = request.FILES.get('archivo_csv')

    # ── VALIDACIONES PREVIAS ──────────────────────────────────────────────────

    if not archivo:
        messages.error(request, "No se ha seleccionado ningún archivo.")
        return redirect('inventario')

    if not archivo.name.endswith('.csv'):
        messages.error(request, "El archivo debe tener extensión .csv")
        return redirect('inventario')

    if archivo.size > 2 * 1024 * 1024:  # 2MB máximo
        messages.error(request, "El archivo CSV no puede superar los 2MB.")
        return redirect('inventario')

    try:
        try:
            contenido = archivo.read().decode('utf-8')
        except UnicodeDecodeError:
            archivo.seek(0)
            contenido = archivo.read().decode('latin-1')

        reader = csv.DictReader(io.StringIO(contenido))

        if reader.fieldnames is None:
            messages.error(request, "El archivo CSV está vacío o no tiene cabecera.")
            return redirect('inventario')

        reader.fieldnames = [f.strip().lower() for f in reader.fieldnames]

        columnas_obligatorias = {'nombre', 'stock', 'umbral_aviso', 'umbral_critico'}
        columnas_csv = set(reader.fieldnames)

        if not columnas_obligatorias.issubset(columnas_csv):
            faltantes = columnas_obligatorias - columnas_csv
            messages.error(
                request,
                f"Faltan columnas obligatorias en el CSV: {', '.join(faltantes)}. "
                f"Las columnas necesarias son: nombre, stock, umbral_aviso, umbral_critico."
            )
            return redirect('inventario')

        # ── IMPORTACIÓN FILA A FILA ───────────────────────────────────────────

        creados   = 0
        errores   = []
        fila_num  = 1  

        with transaction.atomic():
            for fila in reader:
                fila_num += 1

                nombre          = fila.get('nombre', '').strip()
                stock_str       = fila.get('stock', '').strip()
                aviso_str       = fila.get('umbral_aviso', '').strip()
                critico_str     = fila.get('umbral_critico', '').strip()
                referencia      = fila.get('referencia', '').strip() or None
                descripcion     = fila.get('descripcion', '').strip() or ''

                # Validamos nombre
                if not nombre:
                    errores.append(f"Fila {fila_num}: el nombre es obligatorio.")
                    continue

                if len(nombre) > 100:
                    errores.append(f"Fila {fila_num} ({nombre}): el nombre no puede superar 100 caracteres.")
                    continue

                # Validamos que los números son válidos
                try:
                    stock   = int(stock_str)
                    aviso   = int(aviso_str)
                    critico = int(critico_str)
                except ValueError:
                    errores.append(
                        f"Fila {fila_num} ({nombre}): stock, umbral_aviso y umbral_critico "
                        f"deben ser números enteros."
                    )
                    continue

                # Validamos valores negativos
                if stock < 0 or aviso < 0 or critico < 0:
                    errores.append(f"Fila {fila_num} ({nombre}): los valores no pueden ser negativos.")
                    continue

                # Validamos lógica de umbrales
                if aviso <= critico:
                    errores.append(
                        f"Fila {fila_num} ({nombre}): umbral_aviso ({aviso}) debe ser "
                        f"mayor que umbral_critico ({critico})."
                    )
                    continue

                # Creamos el producto
                try:
                    nuevo_p = Producto(
                        nombre=nombre,
                        referencia=referencia,
                        descripcion=descripcion,
                        stock_actual=stock,
                        umbrales_amarillo=aviso,
                        umbrales_rojo=critico,
                        empresa=empresa,
                    )
                    nuevo_p.save()  # save() asigna orden_empresa automáticamente

                    # Registramos en el historial
                    HistorialMovimiento.objects.create(
                        producto_nombre=nuevo_p.nombre,
                        producto_id=nuevo_p.id,
                        producto_orden=nuevo_p.orden_empresa,
                        usuario=request.user,
                        empresa=empresa,
                        tipo_accion='CREACION',
                        cambio=nuevo_p.stock_actual,
                        stock_resultante=nuevo_p.stock_actual,
                        detalles="Importado desde CSV"
                    )
                    creados += 1

                except Exception as e:
                    errores.append(f"Fila {fila_num} ({nombre}): error al guardar — {e}")
                    continue

        if creados > 0:
            messages.success(
                request,
                f"Se han importado {creados} producto{'s' if creados != 1 else ''} correctamente."
            )

        if errores:
            # Agrupamos los primeros 5 errores con saltos de línea HTML
            lista_errores = "<br>• " + "<br>• ".join(errores[:5])
            
            # Si hay más de 5, añadimos el indicador de cuántos faltan
            if len(errores) > 5:
                lista_errores += f"<br>• ... y {len(errores) - 5} error(es) más. Revisa el CSV."

            # Enviamos un único mensaje de error conteniendo el bloque estructurado
            messages.error(
                request, 
                f"Se detectaron problemas en el archivo:{lista_errores}"
            )

        if creados == 0 and not errores:
            messages.warning(request, "El CSV no contenía ninguna fila de datos.")

    except Exception as e:
        messages.error(request, f"Error al procesar el archivo: {e}")

    return redirect('inventario')
# ==============================================================================
# HISTORIAL
# ==============================================================================

@login_required
def registrar_historial_rapido(request, pk):
    empresa  = get_empresa_activa(request)
    producto = get_object_or_404(Producto, pk=pk, empresa=empresa)
    if request.method == 'POST':
        delta = int(request.POST.get('delta', 0))
        if delta != 0:
            HistorialMovimiento.objects.create(
                producto_nombre=producto.nombre,
                producto_id=producto.id,
                producto_orden=producto.orden_empresa,
                usuario=request.user,
                empresa=empresa,
                tipo_accion='AJUSTE_RAPIDO',
                cambio=delta,
                stock_resultante=producto.stock_actual
            )
        return JsonResponse({'status': 'ok'})
    return JsonResponse({'status': 'error'}, status=400)


@login_required
def historial_movimientos(request):
    empresa = get_empresa_activa(request)
    if not empresa:
        return redirect('seleccionar_empresa')
 
    # Base del QuerySet
    movimientos_qs = HistorialMovimiento.objects.filter(
        empresa=empresa
    ).select_related('usuario').order_by('-fecha')
 
    # Capturar filtros
    filtro_tipo  = request.GET.get('tipo', '')
    buscar_texto = request.GET.get('q', '')
    filtro_fecha = request.GET.get('fecha', '')
 
    # Aplicar filtros en base de datos
    if filtro_tipo:
        movimientos_qs = movimientos_qs.filter(tipo_accion=filtro_tipo)
 
    if buscar_texto:
        movimientos_qs = movimientos_qs.filter(
            models.Q(producto_nombre__icontains=buscar_texto) |
            models.Q(usuario__first_name__icontains=buscar_texto)
        )
 
    if filtro_fecha:
        movimientos_qs = movimientos_qs.filter(fecha__date=filtro_fecha)
 
    # Obtener los días únicos con su contador de movimientos (para el acordeón)
    from django.db.models.functions import TruncDate
    from django.db.models import Count
 
    dias_con_movimientos = (
        movimientos_qs
        .annotate(dia=TruncDate('fecha'))
        .values('dia')
        .annotate(total=Count('id'))
        .order_by('-dia')
    )
 
    return render(request, 'stokka/pages/historial.html', {
        'dias':         dias_con_movimientos,
        'empresa':      empresa,
        'filtro_tipo':  filtro_tipo,
        'buscar_texto': buscar_texto,
        'filtro_fecha': filtro_fecha,
    })
 
 
@login_required
def historial_dia_ajax(request):
    """
    Devuelve el HTML con los movimientos de UN día concreto, paginados.
    Llamado via AJAX desde historial.js cuando el usuario abre un día.
 
    GET params:
        fecha  — YYYY-MM-DD (obligatorio)
        page   — número de página (default 1)
        tipo   — filtro tipo acción (opcional)
        q      — filtro texto (opcional)
    """
    empresa = get_empresa_activa(request)
    if not empresa:
        return HttpResponse(status=403)
 
    fecha_str    = request.GET.get('fecha', '')
    page_number  = request.GET.get('page', 1)
    filtro_tipo  = request.GET.get('tipo', '')
    buscar_texto = request.GET.get('q', '')
 
    if not fecha_str:
        return HttpResponse('<p class="text-muted small p-3">Fecha no especificada.</p>')
 
    try:
        from datetime import date as date_type
        fecha_obj = date_type.fromisoformat(fecha_str)
    except ValueError:
        return HttpResponse('<p class="text-danger small p-3">Fecha inválida.</p>')
 
    movimientos_dia = HistorialMovimiento.objects.filter(
        empresa=empresa,
        fecha__date=fecha_obj
    ).select_related('usuario').order_by('-fecha')
 
    if filtro_tipo:
        movimientos_dia = movimientos_dia.filter(tipo_accion=filtro_tipo)
 
    if buscar_texto:
        movimientos_dia = movimientos_dia.filter(
            models.Q(producto_nombre__icontains=buscar_texto) |
            models.Q(usuario__first_name__icontains=buscar_texto)
        )
 
    # 15 movimientos por página dentro de cada día
    from django.core.paginator import Paginator
    paginator = Paginator(movimientos_dia, 15)
    page_obj  = paginator.get_page(page_number)
 
    for mov in page_obj:
        mov.stock_anterior = mov.stock_resultante - mov.cambio
 
    # El parcial ahora está en modales/
    return render(request, 'stokka/modales/historial_dia_parcial.html', {
        'movimientos':  page_obj,
        'fecha':        fecha_str,
        'filtro_tipo':  filtro_tipo,
        'buscar_texto': buscar_texto,
    })

@login_required
@admin_required
def copia_seguridad_view(request):
    empresa  = get_empresa_activa(request)
    membresia = get_membresia_activa(request, empresa)
    copia, _ = CopiaSeguridad.objects.get_or_create(
        empresa=empresa,
        defaults={'datos_json': []}
    )

    if request.method == 'POST':
        accion = request.POST.get('accion')

        def _serializar():
            return [
                {
                    'id':          p.id_formateado,
                    'nombre':      p.nombre,
                    'referencia':  p.referencia or '',
                    'descripcion': p.descripcion or '',
                    'stock':       p.stock_actual,
                    'aviso':       p.umbrales_amarillo,
                    'critico':     p.umbrales_rojo,
                }
                for p in Producto.objects.filter(empresa=empresa)
            ]

        if accion == 'crear_copia':
            copia.datos_json = _serializar()
            copia.save()
            messages.success(request, "Copia de seguridad creada correctamente.")

        elif accion == 'enviar_ultima':
            if not copia.datos_json:
                messages.warning(request, "No hay ninguna copia disponible. Crea una primero.")
            else:
                _enviar_copia_por_correo(request, empresa, copia, membresia)
                messages.success(
                    request,
                    f"Copia del {copia.fecha.strftime('%d/%m/%Y %H:%M:%S')} enviada por correo."
                )

        elif accion == 'crear_y_enviar':
            copia.datos_json = _serializar()
            copia.save()
            _enviar_copia_por_correo(request, empresa, copia, membresia)
            messages.success(request, "Copia creada y enviada por correo.")

        return redirect('inventario')

    return redirect('inventario')

def _enviar_copia_por_correo(request, empresa, copia, membresia):
    output = io.StringIO()
    writer = csv.DictWriter(
        output,
        fieldnames=['id', 'nombre', 'referencia', 'descripcion', 'stock', 'aviso', 'critico']
    )
    writer.writeheader()
    writer.writerows(copia.datos_json)
    csv_content = output.getvalue()

    destinatarios = set()
    dueño = Membresia.objects.filter(empresa=empresa, es_fundador=True).select_related('usuario').first()
    if dueño:
        destinatarios.add(dueño.usuario.email)
    if membresia and membresia.rol == 'admin':
        destinatarios.add(request.user.email)

    context = {
        'empresa':          empresa.nombre,
        'fecha':            copia.fecha.strftime('%d/%m/%Y %H:%M:%S'),
        'total_productos':  len(copia.datos_json),
    }
    html_content = render_to_string('emails/copia_seguridad.html', context)
    text_content = strip_tags(html_content)

    msg = EmailMultiAlternatives(
        subject=f"Copia de seguridad — {empresa.nombre}",
        body=text_content,
        from_email=django_settings.DEFAULT_FROM_EMAIL,
        to=list(destinatarios),
    )
    msg.attach_alternative(html_content, "text/html")
    msg.attach(f'inventario_{empresa.slug}.csv', csv_content, 'text/csv')
    msg.send()
