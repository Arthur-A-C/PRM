"""Segurança na leitura de planilhas enviadas e na busca de concorrentes: <dimension> forjado não decide a largura,
XLS grande é recusado antes do xlrd, erros internos não vazam caminhos e % _ digitados na busca são literais."""
import re
import shutil
import uuid
import zipfile
from types import SimpleNamespace

import pytest
from openpyxl import Workbook
from sqlalchemy.dialects import postgresql, sqlite

from app.services import catalog_table
from app.services.catalog_table import MAX_COLUMNS, read_table
from tests.test_catalog_origin_import import catalog_db, client  # noqa: F401  (fixtures)


def book(path, rows):
    workbook = Workbook()
    for row in rows:
        workbook.active.append(row)
    workbook.save(path)
    return path


def forge_dimension(path, ref):
    """Reescreve o <dimension> da primeira aba (valor controlado por quem envia o arquivo)."""
    forged = path.with_name("forjado.xlsx")
    with zipfile.ZipFile(path) as source, zipfile.ZipFile(forged, "w") as target:
        for item in source.infolist():
            data = source.read(item.filename)
            if item.filename == "xl/worksheets/sheet1.xml":
                data, n = re.subn(rb'<dimension ref="[^"]*"', b'<dimension ref="' + ref.encode() + b'"', data)
                assert n == 1
            target.writestr(item, data)
    shutil.move(forged, path)
    return path


def test_forged_dimension_does_not_define_width(tmp_path):
    path = forge_dimension(book(tmp_path / "catalogo.xlsx", [["SKU", "Nome"], ["001", "Produto"], ["002", "Outro"]]),
                           "A1:XFD1048576")
    table = read_table(path)
    assert table["headers"] == ["SKU", "Nome"]
    assert table["rows"] == [["001", "Produto"], ["002", "Outro"]]


def test_forged_small_dimension_does_not_hide_real_columns(tmp_path):
    path = book(tmp_path / "largo.xlsx", [["SKU", "Nome"], ["001", "Produto"]])
    from openpyxl import load_workbook
    workbook = load_workbook(path); workbook.active.cell(row=2, column=MAX_COLUMNS + 50, value="escondido"); workbook.save(path)
    forge_dimension(path, "A1:B2")
    with pytest.raises(ValueError, match=f"até {MAX_COLUMNS} colunas"):
        read_table(path)


def test_rows_are_padded_to_real_width(tmp_path):
    path = book(tmp_path / "irregular.xlsx", [["SKU", "Nome", "Marca"], ["001", "Produto"], ["002", "Outro", "X"]])
    table = read_table(path)
    assert table["headers"] == ["SKU", "Nome", "Marca"]
    assert all(len(row) == 3 for row in table["rows"])


def test_row_limit_still_applies_with_forged_dimension(tmp_path):
    path = forge_dimension(book(tmp_path / "linhas.xlsx", [["SKU"]] + [[str(i)] for i in range(10)]), "A1:A1048576")
    with pytest.raises(ValueError, match="Limite de linhas"):
        read_table(path, max_rows=5)
    assert len(read_table(path, max_rows=10)["rows"]) == 10


def test_large_xls_is_refused_before_xlrd_loads_it(tmp_path, monkeypatch):
    import xlrd
    monkeypatch.setattr(catalog_table, "MAX_XLS_BYTES", 1024)
    monkeypatch.setattr(xlrd, "open_workbook", lambda *a, **k: pytest.fail("xlrd não deveria abrir o arquivo"))
    path = tmp_path / "grande.xls"
    path.write_bytes(b"\0" * 2048)
    with pytest.raises(ValueError, match="XLS acima"):
        read_table(path)


@pytest.mark.parametrize("error", [OSError(2, "No such file", "/srv/prm/segredo/catalogo.xlsx"),
                                   KeyError("/srv/prm/segredo/xl/worksheets/sheet9.xml"),
                                   zipfile.BadZipFile("/srv/prm/segredo: File is not a zip file")])
def test_import_errors_do_not_leak_internal_details(catalog_db, client, monkeypatch, error):
    from app.routers import catalog_imports
    web, _ = client

    def explode(*args, **kwargs):
        raise error
    monkeypatch.setattr(catalog_imports, "read_table", explode)
    response = web.post("/api/v1/catalog-imports/prepare",
                        data={"company_id": str(catalog_db.companies["portwell"].id), "group": "internal"},
                        files={"file": ("catalogo.xlsx", b"conteudo")}, headers={"X-CSRF-Token": "csrf"})
    assert response.status_code == 422
    assert "/srv/prm" not in response.text and "segredo" not in response.text


def test_validation_messages_are_still_shown(catalog_db, client, monkeypatch):
    from app.routers import catalog_imports
    web, _ = client
    monkeypatch.setattr(catalog_imports, "read_table", lambda *a, **k: (_ for _ in ()).throw(ValueError("Aba inválida.")))
    response = web.post("/api/v1/catalog-imports/prepare",
                        data={"company_id": str(catalog_db.companies["portwell"].id), "group": "internal"},
                        files={"file": ("catalogo.xlsx", b"conteudo")}, headers={"X-CSRF-Token": "csrf"})
    assert response.status_code == 422 and "Aba inválida." in response.json()["detail"]


@pytest.mark.parametrize("dialect", [sqlite.dialect(), postgresql.dialect()])
def test_competitor_search_treats_percent_and_underscore_as_literals(dialect):
    from app.services.commercial_flow import _competitor_query
    user = SimpleNamespace(organization_id=uuid.uuid4())
    compiled = _competitor_query(None, user, SimpleNamespace(id=uuid.uuid4()), q="50%_off\\x").compile(dialect=dialect)
    terms = {v for v in compiled.params.values() if isinstance(v, str)}
    assert terms == {"%50\\%\\_off\\\\x%"}
    assert str(compiled).count("ESCAPE") == 5
