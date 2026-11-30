"""
fetch_jira.py — puxa TODOS os bugs do Jira (projeto BUG) via API REST e gera os
arquivos que o pipeline consome: sweep.json + jira_backlog.json + impedimentos_live.json
+ sobra_live.json + ni_assignee.json + status_changelog.json.

Desde 21/09/2026 também puxa o projeto BACKOFFICE, desde 28/09/2026 também o projeto SUS
("Sustentação"), e desde 30/09/2026 também o projeto PEM ("Produtos e Melhorias") — mesmo
esquema de status/changelog do BUG nos três, confirmado em levantamento de schema com a Jane —
e gera sweep_backoffice.json/sweep_sus.json/sweep_pem.json — arquivos separados. BACKOFFICE/SUS
só são consumidos pelo módulo Desenvolvedores (gen_data.py soma as três fontes por pessoa); PEM
alimenta o módulo próprio "Produtos e Melhoria" (volume lançado, por módulo, ranking — ver
gen_data.py). O módulo Bugs e o resto do pipeline continuam 100% sweep.json/project=BUG, sem
BACKOFFICE/SUS/PEM. status_changelog.json passa a ter as quatro fontes juntas (key já inclui o
prefixo do projeto — BUG-123 vs MB-456 vs SUS-789 vs PEM-789 — sem colisão). BACKOFFICE/SUS/PEM
são fontes SECUNDÁRIAS: se a busca falhar (0 issues), só avisa e mantém o sweep_*.json daquela
fonte como estava — não derruba o pipeline inteiro (diferente do BUG, onde 0 issues sempre
aborta a atualização).

Credenciais via variáveis de ambiente (segredos do GitHub Actions):
  JIRA_BASE_URL   ex.: https://orcafascio.atlassian.net
  JIRA_EMAIL      seu e-mail do Atlassian
  JIRA_API_TOKEN  token de API (id.atlassian.com/manage-profile/security/api-tokens)
"""
import os, json, base64, datetime, collections, urllib.parse, time
import requests

BASE = os.environ.get('JIRA_BASE_URL', 'https://orcafascio.atlassian.net').rstrip('/')

FIELDS = ['status', 'priority', 'resolution', 'created', 'updated', 'resolutiondate',
          'timespent', 'aggregatetimespent', 'issuetype', 'assignee', 'customfield_10073',
          'customfield_10120', 'customfield_10065']

def _auth_headers():
    email = os.environ['JIRA_EMAIL']
    token_ = os.environ['JIRA_API_TOKEN']
    auth = 'Basic ' + base64.b64encode(f'{email}:{token_}'.encode()).decode()
    return {'Authorization': auth, 'Accept': 'application/json', 'Content-Type': 'application/json'}

def fetch_all(jql='project = BUG ORDER BY created ASC'):
    """Puxa todos os issues do escopo `jql` (padrão: projeto BUG), paginando com
    nextPageToken. O endpoint /search/jql NÃO aceita expand=changelog (dá 400 "Invalid
    request payload" mesmo com maxResults baixo) — o changelog é buscado à parte, em lote,
    por fetch_changelogs(). Parâmetro `jql` existe pra reaproveitar essa busca com outro
    escopo (ex.: comparação antes/depois de mudança de escopo), sem duplicar a paginação."""
    HEAD = _auth_headers()
    url = f'{BASE}/rest/api/3/search/jql'
    out, token = [], None
    while True:
        body = {'jql': jql, 'fields': FIELDS, 'maxResults': 100}
        if token:
            body['nextPageToken'] = token
        r = requests.post(url, headers=HEAD, data=json.dumps(body), timeout=60)
        if not r.ok:
            print(f'Jira respondeu {r.status_code}: {r.text[:2000]}')
        r.raise_for_status()
        data = r.json()
        out.extend(data.get('issues', []))
        token = data.get('nextPageToken')
        if not token:
            break
    return out

def fetch_changelogs(issue_ids):
    """Busca o histórico de status de todos os issues via o endpoint dedicado de changelog em
    lote (/changelog/bulkfetch) — usado pela régua oficial de Evolução por módulo (concluído =
    1ª entrada em "Em produção") e pela reconstrução de status num ponto do passado (Carga real
    de trabalho/Sobra, gen_data.py — precisa saber em que status um card estava numa data
    específica, não só as transições nomeadas que os outros campos já extraem). Se o endpoint
    falhar por qualquer motivo (ex.: mudança de contrato da API), avisa e devolve ({}, {}) — o
    pipeline segue rodando sem essa régua (fica None/False pra todo mundo) em vez de derrubar o
    update inteiro.

    Devolve (out, iniciais, assignee_out):
      out[issueId] ....... lista [(epoch_segundos, status_destino), ...] ordenada — mesma forma
                            de sempre, consumida por _first_to_epoch/_first_to em norm().
      iniciais[issueId] .. status ANTES da 1ª transição registrada (fromString da 1ª mudança de
                            status no changelog) — necessário pra reconstruir o status do card
                            em datas anteriores à sua primeira transição. Ausente (dict sem a
                            chave) quando o card nunca mudou de status: nesse caso o status
                            ATUAL do card (campo 'status', sweep.json) É o inicial — quem
                            reconstrói (gen_data.py) já faz esse fallback.
      assignee_out[issueId] .. lista [(epoch_segundos, fromString, toString), ...] ordenada —
                            histórico de reatribuição de responsável (field 'assignee' no
                            changelog, mesmo lote já buscado pro status, sem chamada extra ao
                            Jira). Usado pelo card "Ciclo de vida" do módulo Desenvolvedores
                            (gen_data.py) pra detectar repasse (card que era de uma pessoa e foi
                            reatribuído pra outra) — fromString/toString já vêm como
                            displayName, mesmo formato usado em sweep.json (campo 'assignee')."""
    HEAD = _auth_headers()
    url = f'{BASE}/rest/api/3/changelog/bulkfetch'
    ids = [i for i in issue_ids if i]
    out = {}
    iniciais = {}
    assignee_out = {}
    # Acumula por issue ENTRE páginas (não sobrescreve): o bulkfetch pagina pela resposta do
    # lote como um todo, não por issue — um card com changelog grande pode ter suas
    # 'changeHistories' espalhadas por mais de uma página. Bug real encontrado em 19/10/2026
    # (investigação de 5 casos reais de Ciclo de vida sem o concluído do mês — ver BUG-327/
    # 1060/636/547/1451): a versão antiga fazia `out[iid] = [...]` a cada página, e a última
    # página recebida pra um card SUBSTITUÍA (em vez de completar) o que já tinha sido montado
    # nas páginas anteriores, perdendo a transição real "Em produção" quando ela caía numa
    # página anterior à última. Dedup por (epoch, from, to) pelo mesmo motivo do dedup de
    # assignee_mudancas em gen_data.py — histórico de changelog às vezes repete a mesma
    # entrada.
    _changes_acc = collections.defaultdict(list)
    _assignee_acc = collections.defaultdict(list)
    try:
        BATCH = 200
        for i in range(0, len(ids), BATCH):
            batch = ids[i:i + BATCH]
            token = None
            while True:
                body = {'issueIdsOrKeys': batch}
                if token:
                    body['nextPageToken'] = token
                r = requests.post(url, headers=HEAD, data=json.dumps(body), timeout=60)
                if not r.ok:
                    print(f'changelog/bulkfetch respondeu {r.status_code}: {r.text[:2000]}')
                r.raise_for_status()
                data = r.json()
                for ic in data.get('issueChangeLogs', []):
                    iid = ic.get('issueId')
                    hist = ic.get('changeHistories') or ic.get('histories') or []
                    for h in hist:
                        ep = _to_epoch(h.get('created'))
                        for item in h.get('items', []):
                            if item.get('field') == 'status':
                                _changes_acc[iid].append((ep, item.get('fromString'), item.get('toString')))
                            elif item.get('field') == 'assignee':
                                _assignee_acc[iid].append((ep, item.get('fromString'), item.get('toString')))
                token = data.get('nextPageToken')
                if not token:
                    break
        for iid, changes_full in _changes_acc.items():
            changes_full = sorted(set(changes_full), key=lambda x: x[0] if x[0] is not None else 0)
            out[iid] = [(ep, to) for ep, frm, to in changes_full]
            if changes_full:
                iniciais[iid] = changes_full[0][1]
        for iid, assignee_full in _assignee_acc.items():
            assignee_full = sorted(set(assignee_full), key=lambda x: x[0] if x[0] is not None else 0)
            assignee_out[iid] = assignee_full
    except Exception as e:
        print(f'aviso: falha ao buscar changelog em lote ({e}) — seguindo sem concluido_mes '
              f'(a Evolução por módulo fica sem dado de concluídos até o próximo run).')
        return {}, {}, {}
    return out, iniciais, assignee_out

def fetch_all_com_retentativa(jql='project = BUG ORDER BY created ASC', tentativas=3, espera_s=15):
    """Chama fetch_all(jql) com retentativas. Os projetos têm centenas de issues — uma resposta
    200 com 0 issues é sinal de instabilidade transitória da API do Jira (ou credencial/permissão
    ruim), nunca de que o projeto ficou vazio de verdade. Sem isso, um blip momentâneo já derrubou
    o pipeline (gen_data.py crasha mais na frente com um ValueError sem contexto)."""
    issues = []
    for tentativa in range(1, tentativas + 1):
        issues = fetch_all(jql)
        if issues:
            return issues
        print(f'aviso: tentativa {tentativa}/{tentativas} do Jira ({jql!r}) voltou com 0 issues.')
        if tentativa < tentativas:
            time.sleep(espera_s)
    return issues

# ---- RÉGUA OFICIAL de Evolução por módulo (definida com o setor de desenvolvimento,
# evolucao_bugs.py de referência — atualizada 27/08/2026) ----
# Concluído = mês da 1ª transição do card para "Em produção" (fallback: 1ª transição p/
# "Done"/"Concluído"; fallback final: mês de criação, se o card já está terminal mas o
# changelog não tem a transição registrada). NÃO é a resolutiondate — o Jira deixa esse
# campo vazio boa parte da base. Precisa do changelog (histórico de status) de cada issue.
# "Em produção"/"Done"/"Concluído" convivem com variações de grafia no changelog.
ST_PRODUCAO = ('Em produção', 'Em Produção')
# 'Lançado' (GTMS1) e 'Produção' (PP) — nomes de status terminal próprios de 2 dos 14 projetos
# novos somados ao módulo Desenvolvedores em 20/10/2026 (levantamento de schema confirmou: nenhum
# deles usa resolução "Cancelado X" como BUG/SUS, só "Itens concluídos"; sem exclusão de
# resolução por origem pra esses). Adicionados aqui, não em ST_PRODUCAO, porque fazem o mesmo
# papel de fallback que Done/Concluído já fazem — card desses projetos nunca passa por "Em
# produção" (não têm essa etapa no workflow deles).
ST_DONE = ('Done', 'Concluído', 'Concluido', 'Lançado', 'Produção')
ST_IMP_PRODUTO = 'IMPEDIMENTO PRODUTO'
# DECISÃO DE 01/09/2026: unificação de escopo com evolucao_bugs.py — a partir de agora
# o universo oficial é "project = BUG" (não mais busca por issuetype cruzando projetos, o
# escopo antigo de evolucao_bugs.py). BUG_TYPES é o mesmo filtro Python que evolucao_bugs.py
# sempre aplicou; levantamento real em 01/09/2026 confirmou que o painel BUG só contém esses
# 4 issuetypes (1198 Bug Cliente + 339 Bug QA + 114 Bug Dev + 76 Bug Backoffice = 1727, sem
# sobra) — filtro aqui é hoje um no-op numérico, mas fica explícito como rede de segurança
# caso outro tipo de item (Melhoria, Tarefa, Sub-task...) apareça no painel BUG no futuro.
BUG_TYPES = {'Bug Cliente', 'Bug QA', 'Bug Dev', 'Bug Backoffice'}
TZ_BR = datetime.timezone(datetime.timedelta(hours=-3))

def _to_epoch(dt):
    """Normaliza o 'created' de um item do changelog pra epoch (segundos, float) — o
    /changelog/bulkfetch devolve epoch millis (int), diferente do changelog clássico
    embutido no /search (string ISO). Aceita os dois formatos."""
    if dt is None:
        return None
    if isinstance(dt, (int, float)):
        return dt / 1000
    if isinstance(dt, str):
        try:
            return datetime.datetime.fromisoformat(dt).timestamp()
        except ValueError:
            return None
    return None

def _epoch_month(ep):
    if ep is None:
        return None
    return datetime.datetime.fromtimestamp(ep, tz=TZ_BR).strftime('%Y-%m')

def _epoch_iso(ep):
    if ep is None:
        return None
    return datetime.datetime.fromtimestamp(ep, tz=TZ_BR).isoformat()

def _first_to_epoch(changes, status_names):
    """Epoch (segundos) da 1ª transição PARA qualquer nome em `status_names` (string ou
    tupla). Igual a _first_to, mas devolve o instante exato (não só o mês) — usado pra
    calcular dias corridos/úteis desde a entrada num status, não só "em que mês entrou"."""
    names = (status_names,) if isinstance(status_names, str) else tuple(status_names)
    for ep, to in changes:
        if to in names and ep:
            return ep
    return None

def _first_to(changes, status_names):
    """Mês (YYYY-MM) da 1ª transição PARA qualquer nome em `status_names` (string ou tupla).
    `changes` é uma lista de (epoch_segundos, status_destino) já ordenada por _to_epoch."""
    return _epoch_month(_first_to_epoch(changes, status_names))

def _concluido_mes(status, created, changes):
    """Mês de conclusão pela régua oficial: 1ª entrada em produção; fallback 1ª entrada em
    Done/Concluído; fallback final: mês de criação, pra card já terminal cujo changelog não
    tem a transição registrada."""
    mes = _first_to(changes, ST_PRODUCAO)
    if not mes:
        mes = _first_to(changes, ST_DONE)
        if not mes and status in (ST_PRODUCAO + ST_DONE):
            mes = mm(created)
    return mes

def _first_to_epoch_after(changes, status_names, after_epoch):
    """Igual a _first_to_epoch, mas só considera transições que aconteçam DEPOIS de
    `after_epoch` (exclusive) — usado pra achar o Done/Concluído que vem DEPOIS da entrega
    (Em produção), não um Done de um fluxo anterior do card (ex.: reaberto e refeito)."""
    if after_epoch is None:
        return None
    names = (status_names,) if isinstance(status_names, str) else tuple(status_names)
    for ep, to in changes:
        if ep and ep > after_epoch and to in names:
            return ep
    return None

def _entrega_epoch(changes):
    """Instante exato da entrega pra fins de MTTR (tabela "Qualidade por módulo",
    gen_data.py): 1ª entrada em "Em produção"; fallback 1ª entrada em Done/Concluído — mesmos
    dois primeiros níveis de _concluido_mes acima, só que com o instante exato (não só o mês),
    pra dar pra contar dias úteis desde a criação. SEM o fallback final de _concluido_mes (mês
    de criação pra card terminal sem transição no changelog): pra MTTR isso daria "0 dias",
    o que mediria errado — melhor excluir do cálculo (card sem transição registrada) do que
    fingir uma entrega instantânea."""
    ep = _first_to_epoch(changes, ST_PRODUCAO)
    if ep is None:
        ep = _first_to_epoch(changes, ST_DONE)
    return ep

def norm(issue, changes=None):
    f = issue.get('fields', {})
    def name(x): return (x or {}).get('value') if isinstance(x, dict) and 'value' in (x or {}) else ((x or {}).get('name') if isinstance(x, dict) else None)
    mod = f.get('customfield_10073')
    assignee_obj = f.get('assignee') or {}
    assignee = assignee_obj.get('displayName') or 'Sem responsável'
    # foto do responsável (pro card "Cards em desenvolvimento por desenvolvedor") — vem junto
    # do objeto assignee do Jira, sem precisar de outro campo/chamada. 48x48 é o tamanho pedido;
    # cai pra qualquer outro tamanho disponível se esse não vier.
    avatar_urls = assignee_obj.get('avatarUrls') or {}
    assignee_avatar = avatar_urls.get('48x48') or next(iter(avatar_urls.values()), None)
    status = name(f.get('status'))
    created = f.get('created')
    changes = changes or []
    # data da 1ª entrada em "Em Desenvolvimento" (mesmo changelog já buscado em lote pra
    # concluido_mes acima — reaproveitado aqui, não busca de novo) — pro card "Cards em
    # desenvolvimento por desenvolvedor" calcular "parado há" (dias úteis).
    em_dev_data = _epoch_iso(_first_to_epoch(changes, 'Em Desenvolvimento'))
    # data de entrega (1ª "Em produção", fallback 1ª Done/Concluído — ver _entrega_epoch
    # acima) — pro MTTR da tabela "Qualidade por módulo" (tabela_modulo, gen_data.py): dias
    # úteis até a ENTREGA do dev, não até resolutiondate (vazio em boa parte da base).
    entrega_data = _epoch_iso(_entrega_epoch(changes))
    # Previsibilidade do DEV + "Prioridade & SLA" (gen_data.py) — DECISÃO DE 09/09/2026: régua
    # de tempo de desenvolvimento passou do export manual inputs/suporte_list.csv pro changelog
    # (mesmo /changelog/bulkfetch acima, não busca de novo). Três instantes exatos, sem
    # fallback nenhum entre eles (cada um é o que é; card sem a transição fica de fora do
    # cálculo em gen_data.py, não tenta adivinhar):
    #   nao_iniciado_data ......... 1ª entrada em "Não Iniciado" (início da fila).
    #   producao_data ............. 1ª entrada em "Em produção"/"Em Produção" — PURO, sem o
    #                               fallback pra Done que entrega_data tem acima (ali o
    #                               fallback existe pra MTTR nunca ficar sem dado; aqui
    #                               precisamos do instante exato de "chegou em produção" pra
    #                               medir o dev separado do suporte — usar o fallback
    #                               misturaria os dois).
    #   done_pos_producao_data .... 1ª entrada em Done/Concluído/Concluido DEPOIS de
    #                               producao_data (não antes — senão pegaria um Done de um
    #                               ciclo anterior do card, se ele foi reaberto).
    nao_iniciado_data = _epoch_iso(_first_to_epoch(changes, 'Não Iniciado'))
    _producao_epoch = _first_to_epoch(changes, ST_PRODUCAO)
    producao_data = _epoch_iso(_producao_epoch)
    done_pos_producao_data = _epoch_iso(_first_to_epoch_after(changes, ST_DONE, _producao_epoch))
    # "Card Revisado" (customfield_10120) — multi-checkbox: a API devolve uma lista de opções,
    # cada uma com 'value' (confirmado via API real: [{'value':'Comportamento do Sistema',...}]).
    # Normaliza pra lista simples de strings — hoje só o escape rate (det_series, gen_data.py)
    # usa esse campo, mas fica em sweep.json pra eventual uso futuro por outros painéis.
    card_revisado = [opt.get('value') for opt in (f.get('customfield_10120') or [])]
    # customfield_10065 ("Módulos", plural) — campo de módulo do projeto PEM (levantamento de
    # schema de 30/09/2026): campo DIFERENTE de customfield_10073 ("Módulo", singular, do BUG —
    # quase não usado no PEM/SUS). Multi-select, mesma forma de card_revisado (lista de opções
    # com 'value'). Vazio ([]) pra qualquer projeto que não preenche esse campo — sem custo.
    modulos = [opt.get('value') for opt in (f.get('customfield_10065') or []) if isinstance(opt, dict)]
    return {
        'key': issue.get('key'),
        'status': status,
        'prio': name(f.get('priority')),
        'itype': name(f.get('issuetype')),
        'res': name(f.get('resolution')),
        'created': created,
        'resolved': f.get('resolutiondate'),
        'updated': f.get('updated'),
        'timespent': f.get('timespent') if f.get('timespent') is not None else f.get('aggregatetimespent'),
        'modulo': (mod or {}).get('value') if isinstance(mod, dict) else mod,
        'assignee': assignee,
        'assignee_avatar': assignee_avatar,
        'concluido_mes': _concluido_mes(status, created, changes),
        'em_dev_data': em_dev_data,
        'entrega_data': entrega_data,
        'nao_iniciado_data': nao_iniciado_data,
        'producao_data': producao_data,
        'done_pos_producao_data': done_pos_producao_data,
        'card_revisado': card_revisado,
        'modulos': modulos,
    }

def mm(iso):
    return iso[:7] if iso else None  # 'YYYY-MM'

CHAT = 'Chat de Suporte'
def modclean(m):
    import re
    return 'Não classificado' if not m else re.sub(r'^\d+\s*-\s*', '', str(m)).strip()

def build_outputs(recs):
    # 1) sweep.json (formato do gen_data)
    sweep = [{k: r[k] for k in ('key', 'status', 'prio', 'itype', 'res', 'created', 'resolved', 'updated', 'timespent',
              'modulo', 'assignee', 'assignee_avatar', 'concluido_mes', 'em_dev_data', 'entrega_data',
              'nao_iniciado_data', 'producao_data', 'done_pos_producao_data',
              'card_revisado')} for r in recs]
    json.dump(sweep, open('sweep.json', 'w'), ensure_ascii=False)

    def ischat(r): return modclean(r['modulo']) == CHAT
    def cancel(r): return r['res'] == 'Cancelado QA'
    live = [r for r in recs if not ischat(r)]  # tira Chat de Suporte de tudo

    # 2) jira_backlog.json — método do Diego
    # "Concluído" usa concluido_mes (1ª entrada em "Em produção" via changelog — a mesma
    # régua oficial de evolucao_bugs.py/_concluido_mes acima), NUNCA `updated`. `updated`
    # muda a cada edição tardia do card (comentário, link, anexo, campo) mesmo muito depois
    # da conclusão real, o que vazava bugs pro mês da edição em vez do mês real de conclusão
    # (bug confirmado, ex.: card concluído em novembro reaparecendo como concluído em abril
    # só por causa de uma edição naquele mês).
    criados = collections.Counter()
    concl = collections.Counter()
    for r in live:
        if cancel(r):
            continue
        cm = mm(r['created'])
        if cm and r['status'] != 'IMPEDIMENTO PRODUTO':
            criados[cm] += 1
        if r['concluido_mes']:
            concl[r['concluido_mes']] += 1
    meses = sorted(set(list(criados) + list(concl)))
    jb, inicio = {}, 0
    for m in meses:
        fim = inicio + criados.get(m, 0) - concl.get(m, 0)
        jb[m] = {'inicio': inicio, 'criados': criados.get(m, 0), 'concluidos': concl.get(m, 0), 'acumulado': fim}
        inicio = fim
    json.dump(jb, open('jira_backlog.json', 'w'), ensure_ascii=False, indent=1)

    # 3) impedimentos_live.json
    imp = [r for r in live if r['status'] in ('IMPEDIMENTO DEV', 'IMPEDIMENTO PRODUTO')]
    produto = sum(1 for r in imp if r['status'] == 'IMPEDIMENTO PRODUTO')
    dev = sum(1 for r in imp if r['status'] == 'IMPEDIMENTO DEV')
    def jql_url(jql): return f'{BASE}/issues?jql=' + urllib.parse.quote(jql)
    nochat = 'AND (customfield_10073 is EMPTY OR customfield_10073 != "Chat de Suporte")'
    json.dump({
        'total': len(imp), 'produto': produto, 'dev': dev,
        'snapshot': str(datetime.date.today()),
        'url_all': jql_url(f'project = BUG AND status in ("IMPEDIMENTO DEV","IMPEDIMENTO PRODUTO") {nochat}'),
        'url_produto': jql_url(f'project = BUG AND status = "IMPEDIMENTO PRODUTO" {nochat}'),
        'url_dev': jql_url(f'project = BUG AND status = "IMPEDIMENTO DEV" {nochat}'),
    }, open('impedimentos_live.json', 'w'), ensure_ascii=False, indent=1)

    # 4) sobra_live.json (modo 'full': status -> mês -> qtde, pelos cards ATUALMENTE no status)
    STAT = ['Não Iniciado', 'Em Desenvolvimento', 'IMPEDIMENTO DEV', 'IMPEDIMENTO PRODUTO', 'Revert']
    full = {s: collections.Counter() for s in STAT}
    for r in live:
        if cancel(r):
            continue
        if r['status'] in STAT:
            cm = mm(r['created'])
            if cm:
                full[r['status']][cm] += 1
    json.dump({'full': {s: dict(sorted(full[s].items())) for s in STAT if full[s]}},
              open('sobra_live.json', 'w'), ensure_ascii=False, indent=1)

    # 5) ni_assignee.json — responsável dos cards "Não Iniciado"
    ni = {r['key']: r['assignee'] for r in live if r['status'] == 'Não Iniciado' and not cancel(r)}
    json.dump(ni, open('ni_assignee.json', 'w'), ensure_ascii=False, indent=1)

    print(f'  issues: {len(recs)} | sweep: {len(sweep)} | backlog meses: {len(jb)} | '
          f'impedimentos: {len(imp)} | NI: {len(ni)}')

def build_status_changelog(issues, changelogs, iniciais, recs_all, assignee_changelogs):
    """Monta (sem gravar arquivo — quem chama decide onde/quando gravar, pra dar pra juntar o
    changelog de mais de um projeto no mesmo status_changelog.json) o histórico de status por
    card (key -> {'inicial':..., 'mudancas': [[iso, status], ...], 'assignee_mudancas':
    [[iso, fromString, toString], ...]}), pra gen_data.py reconstruir "em que status o card
    estava numa data X" (usado pela Carga real de trabalho/Sobra, DECISÃO DE 10/09/2026 —
    congelada por mês fechado em carga_modulo_cache.json, ver gen_data.py) e detectar repasse de
    responsável (card "Ciclo de vida" do módulo Desenvolvedores, DECISÃO DE 18/09/2026 —
    assignee_mudancas). Gerado pra TODOS os issues puxados (antes de qualquer filtro de tipo) —
    sem custo real (é só serialização do changelog já buscado em fetch_changelogs, nenhuma
    chamada extra ao Jira) e evita qualquer desalinhamento entre `issues` e `recs` se o filtro
    mudar no futuro; gen_data.py só olha as chaves que existem em sweep*.json de qualquer forma.
    `key` já inclui o prefixo do projeto (BUG-123, MB-456) — sem colisão entre projetos diferentes
    no mesmo arquivo."""
    out = {}
    for i, r in zip(issues, recs_all):
        iid = i.get('id')
        changes = changelogs.get(iid) or []
        mudancas = [[_epoch_iso(ep), to] for ep, to in changes if ep is not None]
        inicial = iniciais.get(iid)
        if inicial is None and not mudancas:
            inicial = r['status']  # nunca mudou de status — o status atual É o inicial
        amud = [[_epoch_iso(ep), frm, to] for ep, frm, to in (assignee_changelogs.get(iid) or []) if ep is not None]
        out[r['key']] = {'inicial': inicial, 'mudancas': mudancas, 'assignee_mudancas': amud}
    return out

def puxar_projeto(jql, obrigatorio, label):
    """Puxa issues + changelog (status e assignee) de um projeto via `jql`. `obrigatorio=True`
    levanta RuntimeError se vier 0 issues após retentativas (mesmo comportamento histórico do
    projeto BUG — 0 issues nunca é o estado real, é sinal de falha de credencial/permissão).
    `obrigatorio=False` (ex.: BACKOFFICE, fonte secundária só pro módulo Desenvolvedores) só
    avisa e devolve ([], {}) — não derruba o pipeline inteiro (Bugs e os outros módulos, que não
    dependem desse projeto, continuam publicando normalmente)."""
    issues = fetch_all_com_retentativa(jql=jql)
    if not issues:
        msg = (f'O Jira retornou 0 issues de {label!r} mesmo após retentativas. Prováveis causas: '
               f'JIRA_BASE_URL/JIRA_EMAIL/JIRA_API_TOKEN inválidos, ou perda de permissão de acesso.')
        if obrigatorio:
            raise RuntimeError(msg + ' Abortando SEM sobrescrever sweep.json/jira_backlog.json/etc.')
        # CORRIGIDO EM 30/11/2026: essa mensagem citava "sweep_backoffice.json"/"BACKOFFICE" fixo,
        # sobrando de quando só existia essa chamada aqui — ao virar genérica pra SUS/PEM/14
        # projetos extras (OUTROS_PROJETOS), passou a citar o projeto errado sempre que QUALQUER
        # um deles voltasse vazio (ex.: os 3 já confirmados vazios no Jira — INFRA/PBIM/PLG,
        # ver nota acima — acusavam falsamente o BACKOFFICE, que na verdade puxou normal).
        print(f'aviso: {msg} sweep_{label.lower()}.json NÃO será atualizado nesta rodada '
              f'(módulo Desenvolvedores segue com o último dado válido de {label}).')
        return [], {}
    print(f'Puxando changelog (histórico de status) em lote — {label}...')
    changelogs, iniciais, assignee_changelogs = fetch_changelogs([i.get('id') for i in issues])
    recs_all = [norm(i, changelogs.get(i.get('id'))) for i in issues]
    status_changelog = build_status_changelog(issues, changelogs, iniciais, recs_all, assignee_changelogs)
    return recs_all, status_changelog

def build_sweep_extra(recs, filename, label):
    """MESMO formato/campos de sweep.json (build_outputs acima), pra uma fonte SECUNDÁRIA do
    módulo Desenvolvedores (BACKOFFICE, SUS, ...) — arquivo próprio (não mistura com
    sweep.json); módulo Bugs continua só project=BUG, só o módulo Desenvolvedores soma essas
    fontes (gen_data.py). Sem filtro de issuetype (diferente de BUG_TYPES no sweep.json
    principal) — todos os tipos do projeto contam, decisão confirmada com a Jane em cada
    levantamento de schema (BACKOFFICE em 21/09/2026, SUS em 28/09/2026)."""
    sweep_extra = [{k: r[k] for k in ('key', 'status', 'prio', 'itype', 'res', 'created', 'resolved', 'updated', 'timespent',
                 'modulo', 'assignee', 'assignee_avatar', 'concluido_mes', 'em_dev_data', 'entrega_data',
                 'nao_iniciado_data', 'producao_data', 'done_pos_producao_data',
                 'card_revisado', 'modulos')} for r in recs]
    json.dump(sweep_extra, open(filename, 'w'), ensure_ascii=False)
    print(f'  {filename}: {len(sweep_extra)} issues ({label})')

if __name__ == '__main__':
    print('Puxando do Jira (BUG)...')
    recs_all, status_changelog = puxar_projeto('project = BUG ORDER BY created ASC', obrigatorio=True, label='BUG')
    fora_do_tipo = sum(1 for r in recs_all if r['itype'] not in BUG_TYPES)
    if fora_do_tipo:
        print(f'  aviso: {fora_do_tipo} issue(s) do painel BUG fora de BUG_TYPES '
              f'(nem Bug Cliente/QA/Dev/Backoffice) — excluído(s) de sweep.json.')
    recs = [r for r in recs_all if r['itype'] in BUG_TYPES]
    build_outputs(recs)

    print('Puxando do Jira (BACKOFFICE)...')
    recs_all_bo, status_changelog_bo = puxar_projeto('project = BACKOFFICE ORDER BY created ASC',
                                                       obrigatorio=False, label='BACKOFFICE')
    status_changelog.update(status_changelog_bo)  # keys já vêm com o prefixo do projeto — sem colisão
    if recs_all_bo:
        build_sweep_extra(recs_all_bo, 'sweep_backoffice.json', 'BACKOFFICE')

    print('Puxando do Jira (SUS)...')
    recs_all_sus, status_changelog_sus = puxar_projeto('project = SUS ORDER BY created ASC',
                                                        obrigatorio=False, label='SUS')
    status_changelog.update(status_changelog_sus)  # keys já vêm com o prefixo do projeto — sem colisão
    if recs_all_sus:
        build_sweep_extra(recs_all_sus, 'sweep_sus.json', 'SUS')

    print('Puxando do Jira (PEM)...')
    recs_all_pem, status_changelog_pem = puxar_projeto('project = PEM ORDER BY created ASC',
                                                        obrigatorio=False, label='PEM')
    status_changelog.update(status_changelog_pem)  # keys já vêm com o prefixo do projeto — sem colisão
    if recs_all_pem:
        build_sweep_extra(recs_all_pem, 'sweep_pem.json', 'PEM')

    # NOVO EM 20/10/2026, a pedido da Jane: "todos os kanbans do Jira que tiverem um
    # desenvolvedor como responsável" — os 14 projetos restantes (fora BUG/BACKOFFICE/SUS/PEM,
    # já tratados acima). Mesmo padrão genérico de puxar_projeto/build_sweep_extra acima — sem
    # filtro de issuetype, obrigatorio=False (projeto vazio hoje não derruba o pipeline).
    # Levantamento de schema (20/10/2026): nenhum desses usa resolução "Cancelado X" como
    # BUG/SUS (só "Itens concluídos"), então sem exclusão de resolução por origem pra eles —
    # ver RES_EXCLUI_POR_ORIGEM_OUTROS em gen_data.py (hoje vazio pra todos). 3 deles (INFRA,
    # PBIM, PLG) estavam com 0 issues nesse levantamento — segue puxando mesmo assim, sem custo
    # (obrigatorio=False já tolera projeto vazio), caso ganhem issues no futuro.
    OUTROS_PROJETOS = ['DL', 'GTMS1', 'INFRA', 'IPCA', 'LDO', 'MEL', 'NF', 'OW', 'PBIM', 'PLG',
                        'PM', 'PP', 'SCDC', 'SOFIA']
    for proj in OUTROS_PROJETOS:
        print(f'Puxando do Jira ({proj})...')
        recs_all_x, status_changelog_x = puxar_projeto(f'project = {proj} ORDER BY created ASC',
                                                         obrigatorio=False, label=proj)
        status_changelog.update(status_changelog_x)  # keys já vêm com o prefixo do projeto — sem colisão
        if recs_all_x:
            build_sweep_extra(recs_all_x, f'sweep_{proj.lower()}.json', proj)

    json.dump(status_changelog, open('status_changelog.json', 'w'), ensure_ascii=False)
    print('OK — arquivos gerados.')
