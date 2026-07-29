"""Scripts de QA e instrumentación del grafo.

Es un paquete real (y no un namespace implícito) porque ``qa/qa.py`` compartía
nombre con el directorio: con ``qa/`` en ``sys.path`` —como lo deja pytest al
recolectar ``qa/test_all_questions.py``— ``import qa`` resolvía al módulo
``qa.py`` y ``qa.snapshots``/``qa.automator`` dejaban de existir. Con este
``__init__.py``, ``qa`` es siempre el paquete y los submódulos son ``qa.qa``,
``qa.automator``, ``qa.snapshots``.

Los scripts se siguen ejecutando igual, tanto sueltos (``python qa/qa.py "…"``)
como por módulo (``python -m qa.snapshots.capture``).
"""
