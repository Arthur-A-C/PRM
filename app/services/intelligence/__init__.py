"""PRM Intelligence: agente de IA que consulta e opera o PRM com as permissões do funcionário logado.

- ``providers``: adaptador de provedor de IA (Claude hoje; outros implementam a mesma interface).
- ``tools``: ferramentas que o modelo pode chamar. Cada uma valida os dados, reutiliza os serviços e rotas
  existentes do PRM (mesmas regras de permissão e auditoria das telas) e devolve um resultado estruturado.
- ``engine``: laço de conversa (contexto, limites, confirmações, auditoria) e persistência.

Documentação: docs/PRM_INTELLIGENCE.md.
"""
