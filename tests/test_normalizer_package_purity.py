"""El paquete ``orchestrator/normalizer`` debe seguir siendo stdlib-puro.

El paquete traduce spans a valores canónicos y nada más: no conoce
``ClassificationResult`` ni ``HeadPrediction``. Eso es lo que mantiene la flecha de
dependencias en un solo sentido (``rules`` → ``normalizer``, nunca al revés) y evita
un ciclo de imports.

Es una propiedad fácil de romper sin darse cuenta: basta con que alguien importe algo
del clasificador —aunque sea solo para una anotación de tipo—. El test corre en un subproceso
porque, dentro de la sesión de pytest, otros tests ya cargaron el clasificador y
``sys.modules`` estaría contaminado.
"""
import subprocess
import sys


def test_importar_el_normalizer_no_carga_al_clasificador():
    code = (
        "import sys, orchestrator.normalizer;"
        "leaked = sorted(m for m in sys.modules if m.startswith('orchestrator.classifier'));"
        "print(','.join(leaked));"
        "sys.exit(1 if leaked else 0)"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, (
        "importar orchestrator.normalizer arrastró al clasificador en runtime: "
        f"{result.stdout.strip() or result.stderr.strip()}\n"
        "El import de ClassificationResult debe vivir bajo `if TYPE_CHECKING:`."
    )
