from datetime import timedelta

from django.core import mail
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from . import demo
from .models import Empresa, HistorialMovimiento, Membresia, Producto, Usuario


class DemoTests(TestCase):
    def entrar(self):
        self.client.post(reverse('login'), {'username': demo.DEMO_EMAIL, 'password': demo.DEMO_PASSWORD})
        return Empresa.objects.filter(es_demo=True).latest('id')

    def crear_empresa_real(self):
        real = Empresa.objects.create(nombre='Demo real', slug='demo-real', plan_activo=True)
        usuario = Usuario.objects.create_user('real@example.com', 'real@example.com', 'x')
        Membresia.objects.create(usuario=usuario, empresa=real, rol='dueño', es_fundador=True)
        return real, usuario

    def test_la_demo_muestra_el_login_relleno(self):
        respuesta = self.client.get(reverse('demo'))
        self.assertContains(respuesta, f'value="{demo.DEMO_EMAIL}"')
        self.assertContains(respuesta, f'value="{demo.DEMO_PASSWORD}"')
        self.assertNotContains(self.client.get(reverse('login')), demo.DEMO_PASSWORD)
        self.assertEqual(Empresa.objects.count(), 0)

    def test_con_otra_contrasena_no_se_entra(self):
        self.client.post(reverse('login'), {'username': demo.DEMO_EMAIL, 'password': 'otra'})
        self.assertNotIn('_auth_user_id', self.client.session)
        self.assertEqual(Empresa.objects.count(), 0)

    def test_se_pueden_ver_todas_las_paginas(self):
        self.entrar()
        for vista in ('index', 'inventario', 'historial_movimientos', 'gestion_usuarios', 'empresa', 'perfil'):
            respuesta = self.client.get(reverse(vista))
            self.assertEqual(respuesta.status_code, 200, vista)
            self.assertContains(respuesta, 'Estás en la demo')

    def test_cada_visitante_tiene_su_empresa(self):
        primera = self.entrar()
        self.client.logout()
        segunda = self.entrar()
        self.assertNotEqual(primera.id, segunda.id)
        ajeno = primera.productos.first()
        self.assertEqual(self.client.post(reverse('aumentar_stock', args=[ajeno.pk])).status_code, 404)

    def test_el_historial_cuadra_con_el_stock(self):
        empresa = self.entrar()
        for p in empresa.productos.all():
            siguiente = p.stock_actual
            for m in HistorialMovimiento.objects.filter(producto_id=p.id).order_by('-fecha'):
                self.assertEqual(m.stock_resultante, siguiente)
                self.assertGreaterEqual(m.stock_anterior, 0)
                siguiente = m.stock_anterior
        hace_dos_dias = timezone.now() - timedelta(days=2)
        self.assertTrue(HistorialMovimiento.objects.filter(fecha__lt=hace_dos_dias).exists())

    def test_el_inventario_se_puede_usar(self):
        empresa = self.entrar()
        p = empresa.productos.first()
        self.client.post(reverse('aumentar_stock', args=[p.pk]))
        self.assertEqual(Producto.objects.get(pk=p.pk).stock_actual, p.stock_actual + 1)
        self.client.post(reverse('añadir_producto'), {
            'nombre': 'Nuevo', 'referencia': 'X-1', 'stock_actual': 5, 'umbrales_amarillo': 4, 'umbrales_rojo': 2})
        self.assertTrue(empresa.productos.filter(nombre='Nuevo', orden_empresa=13).exists())

    def test_acciones_bloqueadas(self):
        empresa = self.entrar()
        nombre, usuarios = empresa.nombre, Usuario.objects.count()
        bloqueadas = [
            ('eliminar_empresa', {'confirmacion': nombre}),
            ('desactivar_empresa_ahora', {}),
            ('empresa', {'accion': 'guardar_datos', 'nombre': 'Otra'}),
            ('copia_seguridad', {'accion': 'crear_y_enviar'}),
            ('copia_seguridad', {'accion': 'enviar_ultima'}),
            ('gestion_usuarios', {'email': 'a@example.com', 'first_name': 'A', 'password': 'Abc12345!', 'rol': 'empleado'}),
            ('editar_perfil', {'first_name': 'Otro'}),
            ('registro_empresa', {'nombre': 'Otra'}),
        ]
        for vista, datos in bloqueadas:
            self.assertRedirects(self.client.post(reverse(vista), datos), reverse('index'), msg_prefix=vista)

        self.client.post(reverse('añadir_producto'), {
            'nombre': 'ConArchivo', 'stock_actual': 5, 'umbrales_amarillo': 4, 'umbrales_rojo': 2,
            'factura': SimpleUploadedFile('f.pdf', b'x')})
        self.assertFalse(empresa.productos.filter(nombre='ConArchivo').exists())

        empresa.refresh_from_db()
        self.assertEqual((empresa.nombre, empresa.plan_activo), (nombre, True))
        self.assertEqual(Usuario.objects.count(), usuarios)
        self.assertEqual(len(mail.outbox), 0)

    def test_la_limpieza_respeta_las_empresas_reales(self):
        real, usuario = self.crear_empresa_real()
        self.entrar()
        Empresa.objects.update(fecha_registro=timezone.now() - timedelta(hours=25))
        demo.limpiar_demos()
        self.assertEqual(list(Empresa.objects.all()), [real])
        self.assertEqual(list(Usuario.objects.all()), [usuario])

    def test_hay_un_tope_de_demos(self):
        self.addCleanup(setattr, demo, 'MAX_DEMOS', demo.MAX_DEMOS)
        demo.MAX_DEMOS = 2
        for _ in range(4):
            demo.crear_demo()
        self.assertEqual(Empresa.objects.filter(es_demo=True).count(), 2)

    def test_una_cuenta_real_no_se_limita(self):
        real, usuario = self.crear_empresa_real()
        self.client.force_login(usuario)
        self.client.get(reverse('seleccionar_empresa'))
        self.client.post(reverse('empresa'), {'accion': 'toggle_renovacion'})
        real.refresh_from_db()
        self.assertFalse(real.renovacion_automatica)

    def test_los_avisos_no_ejecutan_html(self):
        self.entrar()
        respuesta = self.client.get(reverse('buscador_global'), {'q': '<img src=x onerror=alert(1)>'}, follow=True)
        self.assertNotContains(respuesta, '<img src=x')
        self.assertContains(respuesta, '&lt;img src=x')
