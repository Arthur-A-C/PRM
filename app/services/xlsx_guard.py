"""Conferência de um pacote .xlsx ANTES de abri-lo com o openpyxl (defesa contra "zip bomb").

O openpyxl lê ``xl/sharedStrings.xml`` inteiro na memória mesmo em ``read_only``. Um arquivo de 20 MiB com compressão
1000:1 vira ~20 GB ao descompactar e derruba o processo. Aqui só se lê o índice do ZIP (tamanhos declarados), que o
``zipfile`` também faz valer na leitura.
"""
import io
import zipfile

MAX_UNCOMPRESSED = 150 * 1024 * 1024
MAX_PARTS = 2000
MAX_RATIO = 150


def check_xlsx_package(raw: bytes, *, max_uncompressed: int = MAX_UNCOMPRESSED) -> None:
    """Levanta ValueError se o .xlsx for inválido, grande demais descompactado ou com compressão suspeita."""
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            parts = archive.infolist()
    except (zipfile.BadZipFile, OSError) as exc:
        raise ValueError("Arquivo .xlsx inválido ou corrompido.") from exc
    if len(parts) > MAX_PARTS:
        raise ValueError("Planilha com estrutura grande demais.")
    if sum(p.file_size for p in parts) > max_uncompressed:
        raise ValueError("Planilha grande demais depois de descompactada.")
    for p in parts:
        if p.file_size > 1024 * 1024 and (not p.compress_size or p.file_size / p.compress_size > MAX_RATIO):
            raise ValueError("Planilha com compressão suspeita; não foi aberta.")
