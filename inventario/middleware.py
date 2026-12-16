# inventario/middleware.py
from django.contrib import messages
from django.http import JsonResponse
from django.shortcuts import redirect
from django.urls import reverse
from .models import Membresia

class PlanActivoMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if not request.user.is_authenticated:
            return self.get_response(request)

        urls_permitidas = [
            reverse('pasarela_pago'),
            reverse('cancelar_pago'),
            reverse('logout'),
            reverse('seleccionar_empresa'),
            reverse('registro'),
            reverse('registro_usuario'),
            reverse('registro_empresa'),
            '/admin/',
            '/static/',
            '/media/',
        ]

        if any(request.path.startswith(url) for url in urls_permitidas):
            return self.get_response(request)

        # Leemos la empresa activa desde la sesión, igual que el resto de la app
        empresa_id = request.session.get('empresa_activa_id')
        if not empresa_id:
            return self.get_response(request)

        try:
            membresia = request.user.membresias.select_related('empresa').get(empresa_id=empresa_id)
            empresa = membresia.empresa
            if not empresa.plan_activo:
                return redirect('pasarela_pago')
        except Membresia.DoesNotExist:
            pass

        return self.get_response(request)


class DemoMiddleware:
    """
    Limita lo que puede hacer una cuenta de prueba, porque está abierta a cualquiera.
    Es una lista de lo permitido: cualquier acción nueva queda bloqueada por defecto.
    Consultar (GET) está siempre permitido.
    """
    PERMITIDAS = {
        'demo', 'logout', 'seleccionar_empresa',
        'añadir_producto', 'editar_producto', 'eliminar_producto', 'eliminar_masivo',
        'aumentar_stock', 'disminuir_stock', 'registrar_historial_rapido',
        'pref_daltonismo', 'pref_iconos',
    }
    # Vistas con varias acciones: solo se permiten las que no salen de la demo
    ACCIONES = {
        'empresa': {'guardar_tema', 'restablecer_tema'},
        'copia_seguridad': {'crear_copia'},
    }

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        return self.get_response(request)

    def process_view(self, request, view_func, view_args, view_kwargs):
        if request.method in ('GET', 'HEAD', 'OPTIONS') or not request.user.is_authenticated:
            return None
        if not request.user.membresias.filter(empresa__es_demo=True).exists():
            return None

        vista = request.resolver_match.url_name
        permitida = vista in self.PERMITIDAS or request.POST.get('accion') in self.ACCIONES.get(vista, ())
        if permitida and not request.FILES:
            return None

        aviso = "Los archivos no se pueden subir en la demo." if permitida else "Esta acción está desactivada en la demo."
        if request.headers.get('x-requested-with') == 'XMLHttpRequest':
            return JsonResponse({'error': aviso}, status=403)
        messages.info(request, aviso)
        return redirect('index')
