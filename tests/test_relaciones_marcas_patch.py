import unittest
from normalizador.relaciones_marcas import clasificar_relacion


def row(**overrides):
    base = {
        "marca_clave_a": "MARCA A", "marca_clave_b": "MARCA B",
        "tipo_marca_a": "MARCA_DECLARADA", "tipo_marca_b": "MARCA_DECLARADA",
        "prioridades_observadas": "MEDIO_MARCAS_DIFERENTES_REVISAR_JERARQUIA",
        "productos_a": "Producto A modelo 100 || Producto A modelo 200",
        "productos_b": "Producto B modelo 100 || Producto B modelo 200",
    }
    base.update(overrides)
    return base


class TestRelacionesMarcasPatch(unittest.TestCase):
    def test_p0_no_se_oculta_por_generico(self):
        result = clasificar_relacion(row(
            tipo_marca_b="GENERICO",
            prioridades_observadas="ALTO_POSIBLE_EAN_COMPARTIDO_O_DATOS_CORRUPTOS",
        ))
        self.assertEqual(result["prioridad_identidad"], "P0_CRITICO")
        self.assertEqual(result["tipo_relacion"], "CONFLICTO_IDENTIDAD_GTIN")
        self.assertEqual(result["interviene_generico"], "SI")

    def test_marca_generica_no_p0_se_conserva_como_dimension(self):
        result = clasificar_relacion(row(tipo_marca_b="SIN_MARCA"))
        self.assertEqual(result["prioridad_identidad"], "P1_REVISAR_RELACION")
        self.assertEqual(result["tipo_relacion"], "MARCA_VS_GENERICO_O_SIN_MARCA")

    def test_no_confirma_alias_solo_por_similitud_textual(self):
        result = clasificar_relacion(row(
            marca_clave_a="JOHNSONBABY", marca_clave_b="JOHNSONS BABY",
            productos_a="Pañal etapa 1 || Toallitas húmedas",
            productos_b="Molino de café || Cámara digital",
        ))
        self.assertNotEqual(result["tipo_relacion"], "POSIBLE_ALIAS_TEXTUAL")
        self.assertEqual(result["decision_humana"], "PENDIENTE")

    def test_p0_no_se_marca_como_decision_aprobada(self):
        result = clasificar_relacion(row(
            prioridades_observadas="ALTO_POSIBLE_EAN_COMPARTIDO_O_DATOS_CORRUPTOS"
        ))
        self.assertEqual(result["decision_humana"], "PENDIENTE")


if __name__ == "__main__":
    unittest.main()
