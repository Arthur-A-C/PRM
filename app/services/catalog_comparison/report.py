"""Relatório Markdown + CSV/JSON de uma análise. Fica fora do Git (pasta de saída informada na CLI).

Preços marcados como ocultos no pacote próprio saem como "oculto" a menos que ``include_hidden_prices`` seja explícito.
"""
from __future__ import annotations

import csv
import json
from collections import Counter, defaultdict
from pathlib import Path

from app.services.catalog_comparison.matching import DECISION_LABELS

STATE_LABELS = {
    "coberto_mesmo_item": "Cobertura existente (mesmo item)", "coberto_alternativa": "Cobertura existente (alternativa validada)",
    "candidato_a_validar": "Candidato a revisar", "inconclusivo": "Evidência insuficiente (inconclusivo)",
    "possivel_lacuna_configuracao": "Possível lacuna de configuração", "possivel_lacuna_familia": "Possível lacuna de família",
    "sem_candidato": "Sem candidato recuperado", "classificacao_pendente": "Classificação pendente", "fora_de_foco": "Fora de foco",
    "excluido": "Excluído das conclusões comerciais", "correspondencia_confirmada": "Correspondência confirmada",
    "somente_incompativeis": "Somente candidatos incompatíveis", "sem_correspondencia_nos_arquivos": "Sem correspondência nos arquivos",
}


FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def safe_cell(value):
    """Neutraliza injeção de fórmula em CSV: texto que a planilha interpretaria como fórmula ganha um apóstrofo inicial.
    Números (int/float/Decimal) ficam como estão; quem lê o arquivo de volta deve remover o apóstrofo (ver
    ManufacturerCatalogAdapter)."""
    if not isinstance(value, str):
        return value
    if value.startswith(("\t", "\r")) or value.lstrip(" \t").startswith(FORMULA_PREFIXES):
        return "'" + value
    return value


def _csv(path, header, rows):
    with open(path, "w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.writer(stream, delimiter=";")
        writer.writerow(header)
        writer.writerows([safe_cell(v) for v in row] for row in rows)


def _price_cell(offer, include_hidden):
    if offer.get("hidden") and not include_hidden:
        return "oculto"
    return offer["price"] if offer.get("price") is not None else ""


def reason_family(code):
    """Agrupa códigos de motivo: 'requisito_ausente:Potência' → 'requisito_ausente'."""
    return code.split(":", 1)[0]


def write(analysis, checks, out_dir: Path, *, include_hidden_prices=False, run_id=None, reproduction=""):
    out_dir.mkdir(parents=True, exist_ok=True)
    items = analysis.items
    files = {}

    ext_rows, own_rows = [], []
    for c in analysis.coverage:
        item = items[c["key"]]
        best = c["best_pair"] or {}
        cp = c["by_counterpart"]
        if c["direction"] == "externo":
            ext_rows.append([c["key"], c["source"], item.title, item.brand, c["family"], c["domain"], c["state"], c["reason"],
                             cp.get("portwell") or "", cp.get("choice") or "", cp.get("grupo") or "", c["indicators"]["pares_avaliados"],
                             best.get("own_key", ""), best.get("decision", ""), item.classification_rule if hasattr(item, "classification_rule") else ""])
        else:
            own_rows.append([c["key"], c["source"], item.title, c["family"], c["domain"], c["state"], c["reason"], cp.get("eco") or "",
                             cp.get("dimensional") or "", cp.get("grupo") or "", c["indicators"]["pares_avaliados"],
                             best.get("external_key", ""), best.get("decision", "")])
    files["cobertura_externa"] = out_dir / "cobertura_externa.csv"
    _csv(files["cobertura_externa"], ["id_externo", "fonte", "titulo", "marca", "familia", "dominio", "estado", "motivo",
                                       "resultado_portwell", "resultado_choice", "resultado_grupo", "pares_avaliados",
                                       "melhor_par_proprio", "decisao_melhor_par", "regra"], ext_rows)
    files["cobertura_propria"] = out_dir / "cobertura_propria.csv"
    _csv(files["cobertura_propria"], ["id_proprio", "empresa", "titulo", "familia", "dominio", "estado", "motivo", "resultado_eco",
                                       "resultado_dimensional", "resultado_grupo", "pares_avaliados", "melhor_par_externo",
                                       "decisao_melhor_par"], own_rows)

    pair_rows = []
    for p in analysis.pairs:
        price = p["price"]
        hidden = price.get("preco_proprio_oculto") and not include_hidden_prices
        pair_rows.append([p["external_key"], p["own_key"], p["external_source"], p["own_source"], p.get("external_family", ""), p["family"],
                          p["decision"], p["source"], p["reason"], ",".join(p["retrieval"]), ",".join(p.get("codes", [])),
                          ",".join(p["identity"].get("codigos_iguais", [])), p["rank"], p["score"],
                          "sim" if price.get("comparavel") else "não", ",".join(price.get("bloqueios", [])),
                          "oculto" if hidden and price.get("delta_pct") is not None else (price.get("delta_pct") or "")])
    files["pares"] = out_dir / "pares.csv"
    _csv(files["pares"], ["id_externo", "id_proprio", "fonte_externa", "empresa", "familia_externa", "familia_propria", "decisao",
                          "origem_decisao", "motivo", "chaves_recuperacao", "codigos_motivo", "codigos_iguais", "posicao", "pontuacao_texto",
                          "preco_comparavel", "bloqueios_preco", "diferenca_pct"], pair_rows)

    offer_rows = [[i.key, i.source, o["condition"], _price_cell(o, include_hidden_prices), o["price_status"], o["currency"] or "não confirmada",
                   o["availability"], o["availability_raw"], o["stock_raw"], "sim" if o["stock_reliable"] else "não",
                   o["sale_unit"], ",".join(o["blocks"])] for i in items.values() for o in i.offers]
    files["ofertas"] = out_dir / "ofertas.csv"
    _csv(files["ofertas"], ["id", "fonte", "condicao", "preco", "status_preco", "moeda", "disponibilidade", "disponibilidade_original",
                            "estoque_original", "estoque_confiavel", "unidade_venda", "bloqueios"], offer_rows)

    files["matriz_familias"] = out_dir / "matriz_familias.csv"
    states = sorted({s for m in analysis.matrix for s in m["estados"]})
    _csv(files["matriz_familias"], ["sentido", "fonte", "familia", "total", "classificacao_pendente", "pesquisados", "com_candidato",
                                    "confirmados", "inconclusivos", "sem_candidato", "elegiveis_preco"] + states,
         [[m["direction"], m["source"], m["family"], m["total"], m["classificacao_pendente"], m["pesquisados"], m["com_candidato"],
           m["confirmados"], m["inconclusivos"], m["sem_candidato"], m["elegiveis_preco"]] + [m["estados"].get(s, 0) for s in states]
          for m in analysis.matrix])

    inconclusive = [[c["key"], c["direction"], c["source"], c["family"], c["state"], c["reason"]] for c in analysis.coverage
                    if c["state"] in {"inconclusivo", "classificacao_pendente", "sem_candidato", "possivel_lacuna_familia",
                                      "possivel_lacuna_configuracao", "somente_incompativeis"}]
    files["inconclusivos"] = out_dir / "inconclusivos_e_investigar.csv"
    _csv(files["inconclusivos"], ["id", "sentido", "fonte", "familia", "estado", "motivo"], inconclusive)
    files["conflitos_ean"] = out_dir / "conflitos_ean.csv"
    _csv(files["conflitos_ean"], ["ean", "variantes", "fontes", "tratamento"],
         [[c["ean"], " ".join(c["variantes"]), ",".join(c["fontes"]), c["tratamento"]] for c in analysis.ean_conflicts])
    files["dados_a_verificar"] = out_dir / "dados_a_verificar.csv"
    _csv(files["dados_a_verificar"], ["id", "lado", "fonte", "familia", "codigo", "categoria", "severidade", "problema", "detalhe", "acao"],
         [[i["key"], i["side"], i["source"], i["family"], i["code"], i["category"], i["severity"], i["label"], i["detail"], i["action"]]
          for i in analysis.issues])
    files["fila_requisitos"] = out_dir / "fila_definicao_requisitos.json"
    files["fila_requisitos"].write_text(json.dumps(analysis.requirement_queue, ensure_ascii=False, indent=2), encoding="utf-8")
    files["perfis"] = out_dir / "matriz_perfis.json"
    files["perfis"].write_text(json.dumps(analysis.profiles, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    files["verificacoes"] = out_dir / "verificacoes_secao7.json"
    files["verificacoes"].write_text(json.dumps(checks, ensure_ascii=False, indent=2, default=str), encoding="utf-8")

    summary = summary_data(analysis, checks)
    summary.update(run_id=str(run_id) if run_id else None, arquivos={k: v.name for k, v in files.items()}, reproducao=reproduction)
    files["resumo"] = out_dir / "resumo.json"
    files["resumo"].write_text(json.dumps(summary, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    files["relatorio"] = out_dir / "relatorio.md"
    files["relatorio"].write_text(markdown(analysis, summary, checks), encoding="utf-8")
    return files


def summary_data(analysis, checks):
    states = defaultdict(Counter)
    for c in analysis.coverage:
        states[f"{c['direction']}:{c['source']}"][c["state"]] += 1
    reason_codes = Counter()
    reason_detail = Counter()
    for p in analysis.pairs:
        if p["decision"] == "inconclusivo_por_dados":
            for code in p.get("codes", []):
                reason_codes[reason_family(code)] += 1
                reason_detail[code] += 1
    coverage_reasons = Counter((c["direction"], c["state"], c["reason"].split(":")[0][:90]) for c in analysis.coverage
                               if c["state"] in {"inconclusivo", "classificacao_pendente", "sem_candidato"})
    price_blocks = Counter(b for p in analysis.pairs for b in p["price"].get("bloqueios", []))
    return {
        "fontes": {code: {"arquivo": r.file_name, "sha256": r.sha256, "lidos": r.read, "aceitos": len(r.variants),
                          "rejeitados": len(r.rejections), "versao_regras": r.rule_version, "diagnostico": r.diagnostics}
                   for code, r in analysis.results.items()},
        "fontes_ausentes": analysis.missing_sources, "arquivos_nao_reconhecidos": analysis.unknown_files,
        "versoes": analysis.versions, "tempos_segundos": analysis.timings,
        "registros": {"externos": sum(1 for c in analysis.coverage if c["direction"] == "externo"),
                      "proprios": sum(1 for c in analysis.coverage if c["direction"] == "proprio")},
        "estados": {k: dict(v) for k, v in sorted(states.items())},
        "decisoes_pares": dict(Counter(p["decision"] for p in analysis.pairs)), "pares_retidos": len(analysis.pairs),
        "pares_preco_comparavel": sum(1 for p in analysis.pairs if p["price"].get("comparavel")),
        "bloqueios_preco": dict(price_blocks.most_common()),
        "motivos_inconclusivo_pares": dict(reason_codes.most_common()),
        "motivos_inconclusivo_detalhe": dict(reason_detail.most_common(60)),
        "motivos_cobertura": [[d, s, r, n] for (d, s, r), n in coverage_reasons.most_common(60)],
        "conflitos_ean": len(analysis.ean_conflicts), "familias_fila_requisitos": len(analysis.requirement_queue),
        "verificacoes_conferem": sum(1 for c in checks if c["confere"]), "verificacoes_total": len(checks),
    }


def _table(header, rows):
    out = ["| " + " | ".join(header) + " |", "|" + "|".join("---" for _ in header) + "|"]
    out += ["| " + " | ".join(str(c).replace("|", "/").replace("\n", " ") for c in row) + " |" for row in rows]
    return "\n".join(out)


def markdown(analysis, summary, checks):
    lines = ["# Comparador de catálogos — relatório da execução", ""]
    if summary.get("run_id"):
        lines.append(f"Execução `{summary['run_id']}`.")
    lines += [f"Versões: {', '.join(f'{k} `{v}`' for k, v in summary['versoes'].items())}.",
              f"Tempo total: {summary['tempos_segundos'].get('total')} s. Sem API de IA, n8n ou modelo local.", ""]
    if summary.get("reproducao"):
        lines += ["Reprodução:", "", "```", summary["reproducao"], "```", ""]
    if analysis.missing_sources:
        lines += [f"**Fontes ausentes:** {', '.join(analysis.missing_sources)} — a análise cobre apenas as fontes lidas.", ""]
    lines += ["## Fontes e reconciliação", "", _table(
        ["Fonte", "Arquivo", "SHA-256", "Lidos", "Aceitos", "Rejeitados", "Regras"],
        [[k, v["arquivo"], v["sha256"][:16] + "…", v["lidos"], v["aceitos"], v["rejeitados"], v["versao_regras"]]
         for k, v in summary["fontes"].items()]), "",
              f"Cobertura: {summary['registros']['externos']} registros externos e {summary['registros']['proprios']} próprios, "
              "uma linha por registro aceito.", ""]
    lines += ["## Verificações da seção 7 (valores medidos)", "", _table(
        ["Caso", "Referência", "Medido", "Confere"], [[c["caso"], c["esperado"], str(c["medido"])[:400], "sim" if c["confere"] else "**não**"]
                                                    for c in checks]), ""]
    lines += ["## Estado final por fonte", ""]
    all_states = sorted({s for v in summary["estados"].values() for s in v})
    lines += [_table(["Sentido:fonte"] + [STATE_LABELS.get(s, s) for s in all_states],
                     [[k] + [v.get(s, 0) for s in all_states] for k, v in summary["estados"].items()]), ""]
    lines += ["## Pares retidos por decisão", "", _table(["Decisão", "Pares"],
                                                          [[DECISION_LABELS.get(k, k), v] for k, v in sorted(summary["decisoes_pares"].items(), key=lambda kv: -kv[1])]), ""]
    lines += ["## Motivos de inconclusividade", "", "Pares inconclusivos por motivo:", "",
              _table(["Motivo", "Pares"], list(summary["motivos_inconclusivo_pares"].items())), "",
              "Detalhe (60 mais frequentes):", "", _table(["Código", "Pares"], list(summary["motivos_inconclusivo_detalhe"].items())), "",
              "Registros sem decisão conclusiva (estado, motivo):", "",
              _table(["Sentido", "Estado", "Motivo", "Registros"], summary["motivos_cobertura"]), ""]
    comparable = summary["pares_preco_comparavel"]
    lines += ["## Preços", ""]
    if not comparable:
        lines.append("**0 pares com preço comparável.** Bloqueios encontrados nos pares retidos:")
    else:
        lines.append(f"{comparable} pares com preço comparável (diferença = 100 × (nosso/concorrente − 1)).")
    lines += ["", _table(["Bloqueio", "Pares"], list(summary["bloqueios_preco"].items())), ""]
    lines += ["## Matriz família × fonte (externos, 40 maiores)", ""]
    ext_matrix = sorted((m for m in analysis.matrix if m["direction"] == "externo"), key=lambda m: -m["total"])[:40]
    lines += [_table(["Fonte", "Família", "Total", "Classif. pendente", "Pesquisados", "Com candidato", "Confirmados", "Inconclusivos",
                      "Sem candidato", "Elegíveis a preço"],
                     [[m["source"], m["family"], m["total"], m["classificacao_pendente"], m["pesquisados"], m["com_candidato"],
                       m["confirmados"], m["inconclusivos"], m["sem_candidato"], m["elegiveis_preco"]] for m in ext_matrix]),
              "", "Matriz completa (todas as famílias e fontes, inclusive próprias): `matriz_familias.csv`.", ""]
    lines += ["## Fila de definição de requisitos", "",
              f"{len(analysis.requirement_queue)} famílias com perfil pendente ou requisito obrigatório frequentemente ausente "
              "(`fila_definicao_requisitos.json`).", "",
              _table(["Família", "Perfil", "Registros", "Requisitos ausentes frequentes"],
                     [[q["family"], q["status_perfil"], q["registros"], ", ".join(f"{k} ({v})" for k, v in q["requisitos_ausentes_frequentes"].items())]
                      for q in sorted(analysis.requirement_queue, key=lambda q: -q["registros"])[:40]]), ""]
    q = analysis.quality or {}
    if q:
        lines += ["## Dados faltantes ou incorretos a verificar", "",
                  f"{q['total']} pendências em registros das quatro fontes (`dados_a_verificar.csv`, uma linha por registro e problema).", ""]
        lines += [f"- {note}" for note in q.get("observacoes_gerais", [])] + [""]
        lines += [_table(["Problema", "Categoria", "Severidade", "Registros", "Por fonte", "Ação"],
                         [[t["rotulo"], t["categoria"], t["severidade"], t["registros"], ", ".join(f"{k} {v}" for k, v in t["fontes"].items()),
                           t["acao"]] for t in q["tipos"]]), ""]
    lines += ["## Conflitos de EAN", "", f"{len(analysis.ean_conflicts)} EANs válidos repetidos em mais de uma variante (registrados, nunca mesclados): "
              "`conflitos_ean.csv`.", ""]
    lines += ["## Arquivos", ""] + [f"- `{name}`" for name in summary["arquivos"].values()] + [""]
    lines += ["Preços próprios marcados como ocultos no pacote aparecem como `oculto` nas exportações.", ""]
    return "\n".join(lines)
