"""Apply narrowly scoped navigation/cache changes to the production base image."""
from pathlib import Path

root = Path('/app')
page = root / 'app/routers/pages.py'
text = page.read_text(encoding='utf-8')
needle = '        if auth.user.role not in MANAGERS:\n'
assert text.count(needle) == 1, 'Production navigation changed; review required'
text = text.replace(needle, '        if title == "Comparador":\n            return RedirectResponse("/comparador/catalogos", status_code=303)\n' + needle)
page.write_text(text, encoding='utf-8')
shell = root / 'app/templates/shell.html'
text = shell.read_text(encoding='utf-8')
text = text.replace("path='/js/catalog-comparison.js') }}?v=20261105-3", "path='/js/catalog-comparison.js') }}?v=20261106-revised")
text = text.replace("path='/css/catalog-comparison.css') }}?v=20261105-4", "path='/css/catalog-comparison.css') }}?v=20261106-revised")
shell.write_text(text, encoding='utf-8')
