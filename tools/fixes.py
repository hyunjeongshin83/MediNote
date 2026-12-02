#!/usr/bin/env python3
"""이슈에 적힌 「고칠 것」을 읽어 냅니다.

왜 있나
-------
조사하는 쪽(예약 리서치)과 고치는 쪽(Claude Code)이 다릅니다. 사이에 사람이 없어서,
읽는 쪽이 기계적으로 집어낼 수 있어야 합니다. 형식은 docs/FIX-FORMAT.md 에 있습니다.

    ```fix
    id:     MN-14-3
    파일:   …
    막는것: 없음
    상태:   대기
    ```

쓰는 법
-------
    python3 tools/fixes.py              사람이 읽는 표
    python3 tools/fixes.py --todo       막는 것 없고 아직 대기인 것만 (반영 대상 · 준비물이 남았거나 (예약 작업) 인 카드는 뺍니다)
    python3 tools/fixes.py --json       기계가 읽는 목록
    python3 tools/fixes.py --report     docs/FIXES.md 를 다시 만듭니다
    (상태 `환경 대기 · <무엇>` 은 「환경이 막은 것」 표로, 결정 없이 30일 넘은 대기는 「오래된 대기」 절로 갑니다)
    python3 tools/fixes.py --pin-check  이 파일이 tools/fixes.pin 에 적힌 원본(QA-tool)과 같은지 (손으로 고쳤으면 1)

    --repo owner/name   다른 저장소 (기본값은 이 저장소)
    --from  issues.json GitHub API 응답을 미리 받아 둔 파일에서 읽습니다

이 파일은 hyunjeongshin83/QA-tool 의 tools/fixes/fixes.py 한 벌이 원본입니다 (MN-236-2 · 대표님 결정).
앱 저장소에서 손으로 고치지 마세요 — 원본을 고치고 tools/fixes.pin 을 새로 적습니다.
저장소별 값(기본 저장소)은 같은 폴더의 fixes.config.json 에 둡니다.

이슈를 직접 받아 오려면 GITHUB_TOKEN 이 필요합니다. 없으면 --from 을 쓰거나,
저장소에 들어 있는 docs/FIXES.md 를 읽으십시오.
"""

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _load_config():
    """저장소별 값은 이 파일 옆 fixes.config.json 에 둡니다 — 이 파일 자체는 저장소마다 같아야 합니다."""
    path = Path(__file__).resolve().with_name('fixes.config.json')
    try:
        cfg = json.loads(path.read_text(encoding='utf-8'))
        repo = cfg['default_repo']
        if not re.fullmatch(r'[\w.-]+/[\w.-]+', repo):
            raise ValueError(repo)
        return repo
    except (OSError, KeyError, ValueError) as e:
        sys.exit('tools/fixes.config.json 이 없거나 틀렸습니다 ({"default_repo": "owner/name"} 이어야 합니다): %s' % e)


KEYS = ['id', '파일', '무엇', '어떻게', '확인', '막는것', '준비물', '상태']
BLOCK = re.compile(r'```fix[ \t]*\n(.*?)```', re.S)


def parse_blocks(body, issue_no, issue_title):
    """이슈 본문에서 fix 칸을 꺼냅니다. 칸 밖의 글은 무시합니다."""
    out = []
    for m in BLOCK.finditer(body or ''):
        item = {'이슈': issue_no, '제목': issue_title}
        questions = []
        for line in m.group(1).splitlines():
            line = line.strip()
            if not line or ':' not in line:
                continue
            k, v = line.split(':', 1)
            k, v = k.strip(), v.strip()
            if k in KEYS:
                item[k] = v
            elif k == '질문' and v:
                # 「질문:」 을 막는것 줄 아래에 따로 적어도 읽습니다 — 예전에는 KEYS 에 없어 조용히 버려져
                # 질문이 달린 카드가 「질문 없음」으로 세어졌습니다 (2026-12-02 · 메디노트 #248 · 백신노트 #276)
                questions.append(v)
        blocked = item.get('막는것', '').strip()
        # 막는것이 없는 카드(없음 · 없음 (대표님 결정 …))는 질문을 읽지 않습니다. 단서가 달린 「없음 (…) — 단 …」 은 사람 대기라 읽습니다.
        # 막는것 줄에 내용이 있는 질문이 이미 있으면 또 붙이지 않습니다 (빈 「질문:」 이나 본문 속 낱말은 질문이 아닙니다).
        free = blocked in ('', '없음') or blocked.startswith('없음 (대표님 결정')
        if questions and not free and not re.search(r'질문\s*[:：]\s*\S', blocked):
            item['막는것'] = blocked + ' 질문: ' + ' '.join(questions)
        if 'id' in item:
            out.append(item)
        else:
            # id 가 없으면 중복 반영을 막을 수 없으므로 세지 않고 알립니다
            print('⚠ 이슈 #%s 의 fix 칸에 id 가 없습니다 — 건너뜁니다' % issue_no,
                  file=sys.stderr)
    return out


def _undecided_free(item):
    """결정은 끝났거나 처음부터 결정이 필요 없는 항목인가 (막는것 칸만 본다)."""
    blocked = item.get('막는것', '').strip()
    # 「없음 (대표님 결정 YYYY-MM-DD · …)」 처럼 대표님 결정 기록이 붙은 것도 막는 것이 없는 것입니다 — 예약 작업이 결정을 이렇게 적습니다.
    # 「없음 (문서의 사실 오류) — 단 … 미룸」 같은 단서 달린 것은 그대로 사람 대기에 둡니다 (#164 Sourcery).
    return blocked in ('없음', '') or blocked.startswith('없음 (대표님 결정')


def needs_hands(item):
    """결정은 끝났지만 에이전트가 혼자 끝낼 수 없는 항목인가 (#229 MN-229-1).

    · 준비물 — 사람이 가져와야 할 값·파일·설정이 남았다 (`준비물: <누가> <무엇을>`). 「예」 뒤에도 남는 것
    · 예약 작업 — `파일:` 이 「(예약 작업)」 으로 시작하면 지시문을 고치는 길이 에이전트에게 닫혀 있다
    이런 항목은 「바로 반영」 숫자에 세지 않습니다 — 일거리처럼 보이지만 아무 세션도 끝낼 수 없었습니다.
    """
    if not item.get('상태', '').strip().startswith('대기') or not _undecided_free(item):
        return False
    prep = item.get('준비물', '').strip()
    if prep and prep != '없음':
        return True
    return item.get('파일', '').strip().startswith('(예약 작업)')


def todo(item):
    """사람 확인 없이 지금 반영해도 되는 항목인가."""
    state = item.get('상태', '').strip()
    return _undecided_free(item) and state.startswith('대기') and not needs_hands(item)


def _get(url, token):
    req = urllib.request.Request(url, headers={
        'Accept': 'application/vnd.github+json',
        'Authorization': 'Bearer ' + token,
        'User-Agent': 'fixes.py',
    })
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)


_STALE = []     # 재시도 뒤에도 안 보인 이슈 번호 — --report 가 덮어쓰지 않게 하는 데 씁니다


def _list_open(repo, token, tries=3, wait=2):
    """열린 이슈 목록. 방금 올린 이슈가 목록에 아직 안 뜨면(몇 초 늦게 나타남) 잠깐 기다려 다시 받습니다.

    2026-10-07 에 이슈를 올린 직후 --report 를 돌리면 새 이슈가 빠진 FIXES.md 가 두 번 만들어졌습니다 (#83).
    가장 최근 이슈·PR 열다섯 건 중 열린 이슈(PR 아님)가 목록에 없으면 늦은 것으로 보고 다시 받습니다.
    """
    base = 'https://api.github.com/repos/%s/issues' % repo
    for i in range(tries):
        out = []
        for page in range(1, 51):      # (50쪽 = 5000건 · 백신노트가 전부터 쓰던 상한 — #265 Codex) 열린 이슈가 백 건을 넘으면 오래된 것이 목록에서 잘려 FIXES.md 에서 빠집니다 (2026-11-16 #204 를 올린 뒤 MN-15-1~4 가 사라짐)
            part = _get(base + '?state=open&per_page=100&page=%d' % page, token)
            out.extend(part)
            if len(part) < 100:
                break
        have = {x['number'] for x in out}
        try:
            recent = _get(base + '?state=all&per_page=15&sort=created&direction=desc', token)
        except urllib.error.URLError:      # 늦음 점검이 안 되면 받은 목록을 그대로 씁니다
            return out
        missing = [x['number'] for x in recent
                   if 'pull_request' not in x and x.get('state') == 'open' and x['number'] not in have]
        if not missing or i == tries - 1:
            if missing:
                _STALE[:] = missing
                print('⚠ 이슈 #%s 가 목록에 아직 안 보입니다 — 한 번 더 돌려 보세요'
                      % ', #'.join(map(str, missing)), file=sys.stderr)
            return out
        time.sleep(wait)
    return out


def fetch(repo, token):
    """열려 있는 이슈와 그 댓글을 함께 받아 옵니다.

    fix 칸은 이슈 본문에 두는 것이 원칙이지만, 이미 올라간 이슈에 나중에 붙일 때는
    댓글로도 답니다. 본문을 고쳐 쓰면 조사한 사람이 적은 글이 바뀌기 때문입니다.
    """
    out = _list_open(repo, token)
    for iss in out:
        if 'pull_request' in iss:
            continue
        if not iss.get('comments'):
            continue
        cs = []
        for page in range(1, 51):      # 댓글은 한 쪽에 서른 개 — 뒤쪽 댓글의 고칠 것·상태 고침이 빠지지 않게 쪽마다 받습니다
            try:
                part = _get('https://api.github.com/repos/%s/issues/%s/comments?per_page=100&page=%d'
                            % (repo, iss['number'], page), token)
            except (urllib.error.HTTPError, urllib.error.URLError) as e:
                # 댓글이 빠진 채로 만들면 댓글로 단 카드·상태 고침이 사라진 FIXES.md 가 됩니다 — 멈춥니다
                sys.exit('이슈 #%s 의 댓글을 받지 못했습니다 (%s) — 빠진 채로 목록을 만들지 않습니다. 다시 돌려 주세요.'
                         % (iss['number'], getattr(e, 'code', e)))
            cs.extend(part)
            if len(part) < 100:
                break
        iss['_comments'] = [c.get('body') or '' for c in cs]
    return out


def collect(repo, from_file):
    if from_file:
        raw = json.loads(Path(from_file).read_text(encoding='utf-8'))
    else:
        token = os.environ.get('GITHUB_TOKEN') or os.environ.get('GH_TOKEN')
        if not token:
            sys.exit('GITHUB_TOKEN 이 없습니다. --from 으로 미리 받아 둔 파일을 주거나,\n'
                     'docs/FIXES.md 를 읽으십시오.')
        try:
            raw = fetch(repo, token)
        except urllib.error.HTTPError as e:
            sys.exit('이슈를 받지 못했습니다 (%s). 토큰 권한을 확인하십시오.' % e.code)

    items = []
    for iss in raw:
        if 'pull_request' in iss:        # PR 은 이슈 목록에 섞여 옵니다
            continue
        text = iss.get('body') or ''
        for c in iss.get('_comments', []):
            text += '\n\n' + c
        group = parse_blocks(text, iss.get('number'), iss.get('title', ''))
        for g in group:
            g['생성일'] = (iss.get('created_at') or '')[:10]      # 사람 대기 나이를 셀 때 씁니다
        items.append(group)

    flat = [x for group in items for x in group]

    # 같은 id 가 두 번 나오면 뒤엣것을 씁니다 — 댓글로 고쳐 단 것이 본문보다 새것입니다
    seen = {}
    for x in flat:
        seen[x['id']] = x
    return list(seen.values())


def table(items):
    if not items:
        return '  없음\n'
    w = max(len(x.get('id', '')) for x in items)
    lines = []
    for x in items:
        mark = '→' if todo(x) else ' '
        lines.append('  %s %-*s  #%-3s %s' % (
            mark, w, x.get('id', '?'), x.get('이슈', '?'), x.get('파일', '')))
        lines.append('     %s' % x.get('무엇', ''))
        if not todo(x):
            why = x.get('막는것', '').strip()
            st = x.get('상태', '').strip()
            if needs_hands(x):
                lines.append('     ✋ 사람 손 필요 — %s' % (x.get('준비물', '').strip() or '예약 작업 지시문'))
            else:
                lines.append('     ⏸ %s' % (why if why not in ('없음', '') else st))
        lines.append('')
    return '\n'.join(lines)


def _age_line(blocked, today=None):
    """사람 대기 항목이 며칠 묵었는지 — 가장 오래된 것과 중앙값. 이슈 생성일에서 오늘까지로 셉니다 (이슈 본문은 쓰지 않음)."""
    import datetime, statistics
    today = today or datetime.datetime.now(datetime.timezone.utc).date()
    days = []
    for x in blocked:
        try:
            days.append(((today - datetime.date.fromisoformat(x['생성일'])).days, x.get('id')))
        except (KeyError, ValueError):
            continue
    if not days:
        return ''
    oldest = max(days)
    med = statistics.median(d for d, _ in days)
    return '사람 대기 나이   가장 오래된 %d일 (%s) · 중앙값 %g일 · 기준 %s' % (oldest[0], oldest[1], med, today.isoformat())


def _question_line(blocked, today=None):
    """사람이 정해야 할 카드(막는것 있음) 가운데 「질문:」이 없는 것 — 한 마디로 답할 수 있는 모양이 아닙니다 (#152 MN-152-1).
    음성 브리핑 길은 「결정 대기: <id> → 답」 한 줄이라, 질문이 없는 카드는 그 길로 답할 수 없습니다."""
    import datetime
    today = today or datetime.datetime.now(datetime.timezone.utc).date()
    # 사람 대기만 센다 — 「없음」 · 「없음 (대표님 결정 …)」 은 뺍니다. 단서 달린 「없음 (…) — 단 …」 은 사람 대기라 넣습니다 (Sourcery #41).
    need = [x for x in blocked if not _undecided_free(x)]
    if not need:
        return ''
    # 내용 있는 질문만 질문입니다 (빈 「질문:」 자리는 질문이 아닙니다)
    noq = [x for x in need if not re.search(r'질문\s*[:：]\s*\S', x.get('막는것', ''))]
    old = 0
    for x in noq:
        try:
            if (today - datetime.date.fromisoformat(x['생성일'])).days >= 30:
                old += 1
        except (KeyError, ValueError):
            pass
    return '질문 없는 대기   %d건 / %d건 (그중 30일 넘은 것 %d건)' % (len(noq), len(need), old)


OLD_DAYS = 30


def _days_old(item, today=None):
    """이슈를 올린 날부터 며칠 됐는지. 날짜를 모르면 0 (오래된 대기로 보내지 않습니다)."""
    import datetime
    today = today or datetime.datetime.now(datetime.timezone.utc).date()
    try:
        return (today - datetime.date.fromisoformat(item['생성일'])).days
    except (KeyError, ValueError):
        return 0


def report(items, repo):
    t = [x for x in items if todo(x)]
    hands = [x for x in items if needs_hands(x)]
    blocked = [x for x in items if not todo(x) and not needs_hands(x) and x.get('상태', '').startswith('대기')]
    env = [x for x in items if x.get('상태', '').startswith('환경 대기')]   # 도구·망·콘솔이 막은 것 — 사람 대기에 섞이면 나이가 부풀고 3부에서 대표님께 묻게 됨 (#49 MN-49-3)
    old = [x for x in blocked if _days_old(x) >= OLD_DAYS]                  # 결정 없이 30일 넘은 것 — 별도 절로 (#59 MN-59-2)
    fresh = [x for x in blocked if x not in old]
    done = [x for x in items if x.get('상태', '').startswith('반영됨')]
    held = [x for x in items if x.get('상태', '').startswith('보류')]
    doing = [x for x in items if x.get('상태', '').startswith('진행')]   # 어느 세션이 맡아 고치는 중 — 끊기면 여기서 이어받습니다

    L = []
    A = L.append
    A('# 고칠 것 — 지금 상태')
    A('')
    A('`tools/fixes.py --report` 가 만든 것입니다. **손으로 고치지 마세요** —')
    A('고칠 것은 이슈 본문의 `fix` 칸입니다 (형식은 `docs/FIX-FORMAT.md`).')
    A('')
    A('```')
    A('저장소       %s' % repo)
    A('바로 반영    %d 건' % len(t))
    A('사람 대기    %d 건 (그중 %d일 넘은 것 %d 건 — 아래 「오래된 대기」 절)' % (len(blocked), OLD_DAYS, len(old)))
    A('환경 대기    %d 건' % len(env))
    A('결정 끝남·손 필요  %d 건' % len(hands))
    A('반영됨       %d 건' % len(done))
    A('진행 중      %d 건' % len(doing))
    A('보류         %d 건' % len(held))
    age = _age_line(blocked)
    if age:
        A(age)
    qline = _question_line(blocked)
    if qline:
        A(qline)
    A('```')
    A('')

    A('## 바로 반영해도 되는 것')
    A('')
    A('(준비물이 남았거나 `파일:` 이 `(예약 작업)` 인 카드는 막는것이 없어도 여기가 아니라 아래 「사람 손이 필요한 것」입니다.)')
    A('')
    A('`막는것: 없음` 이고 아직 `대기` 인 것입니다. **사람 확인 없이 고쳐도 됩니다.**')
    A('')
    if t:
        for x in t:
            A('### `%s` — 이슈 #%s' % (x.get('id'), x.get('이슈')))
            A('')
            A('| | |')
            A('|---|---|')
            A('| 파일 | `%s` |' % x.get('파일', ''))
            A('| 무엇 | %s |' % x.get('무엇', ''))
            A('| 어떻게 | %s |' % x.get('어떻게', ''))
            A('| 확인 | %s |' % x.get('확인', ''))
            A('')
    else:
        A('없습니다.')
        A('')

    A('## 결정은 끝났고 사람 손이 필요한 것')
    A('')
    A('`막는것` 은 없지만 **에이전트가 혼자 끝낼 수 없는 것**입니다 — `준비물:` 이 남았거나 `파일:` 이 `(예약 작업)` 인 카드. 「바로 반영」 숫자에 세지 않습니다.')
    A('')
    if hands:
        A('| id | 이슈 | 파일 | 무엇 | 준비물 · 까닭 |')
        A('|---|---|---|---|---|')
        for x in hands:
            why = x.get('준비물', '').strip()
            if not why or why == '없음':
                why = '예약 작업 지시문 — 그 작업을 가진 세션이 고침'
            cell = lambda v: str(v).replace('|', '\\|').replace('\n', ' ')   # 이슈 글이 표를 깨지 않게 (#233 Sourcery)
            A('| `%s` | #%s | %s | %s | %s |' % (x.get('id'), x.get('이슈'), cell(x.get('파일', '')), cell(x.get('무엇', '')), cell(why)))
    else:
        A('없습니다.')
    A('')

    A('## 사람이 정해야 넘어가는 것')
    A('')
    if fresh:
        A('| id | 이슈 | 무엇 | 막는 것 |')
        A('|---|---|---|---|')
        for x in fresh:
            A('| `%s` | #%s | %s | **%s** |' % (
                x.get('id'), x.get('이슈'), x.get('무엇', ''), x.get('막는것', '')))
    else:
        A('없습니다.')
    A('')

    A('## 오래된 대기 — 결정 없이 %d일 넘은 것' % OLD_DAYS)
    A('')
    A('지우지 않았습니다. 큐가 사실보다 길어 보이지 않게 따로 모았고, **닫을지(보류로 돌릴지) 정해 주시면 됩니다.**')
    A('')
    if old:
        A('| id | 이슈 | 나이 | 무엇 | 막는 것 |')
        A('|---|---|---|---|---|')
        for x in sorted(old, key=lambda y: -_days_old(y)):
            A('| `%s` | #%s | %d일 | %s | **%s** |' % (
                x.get('id'), x.get('이슈'), _days_old(x), x.get('무엇', ''), x.get('막는것', '')))
    else:
        A('없습니다.')
    A('')

    if env:
        A('## 환경이 막은 것')
        A('')
        A('도구·망·콘솔 설정이 막아 **결정이 아니라 환경이 풀려야** 넘어가는 것입니다 (`상태: 환경 대기 · <무엇이 막는지>`). 사람 대기 나이에 세지 않고, 대표님께 묻는 3부에 올리지 않습니다.')
        A('')
        A('| id | 이슈 | 무엇 | 막는 것 |')
        A('|---|---|---|---|')
        for x in env:
            st = x.get('상태', '')
            why = st.split('·', 1)[1].strip() if '·' in st else ''
            A('| `%s` | #%s | %s | %s |' % (x.get('id'), x.get('이슈'), x.get('무엇', ''), why))
        A('')

    if done:
        A('## 이미 반영된 것')
        A('')
        A('| id | 이슈 | 무엇 | 커밋 · PR |')
        A('|---|---|---|---|')
        for x in done:
            st = x.get('상태', '')
            commit = st.split('·', 1)[1].strip() if '·' in st else ''
            A('| `%s` | #%s | %s | `%s` |' % (
                x.get('id'), x.get('이슈'), x.get('무엇', ''), commit))
        A('')

    if doing:
        A('## 진행 중')
        A('')
        A('어느 세션이 맡아 고치고 있습니다. 그 세션이 끝났는데 여기 남아 있으면 이어받아 고칩니다.')
        A('')
        A('| id | 이슈 | 무엇 | 상태 |')
        A('|---|---|---|---|')
        for x in doing:
            A('| `%s` | #%s | %s | %s |' % (x.get('id'), x.get('이슈'), x.get('무엇', ''), x.get('상태', '')))
        A('')

    if held:
        A('## 보류')
        A('')
        A('| id | 이슈 | 까닭 |')
        A('|---|---|---|')
        for x in held:
            A('| `%s` | #%s | %s |' % (x.get('id'), x.get('이슈'), x.get('상태', '')))
        A('')

    A('---')
    A('')
    A('반영한 뒤에는 **이슈의 `fix` 칸에서 `상태` 를 `반영됨 · #<PR 번호>` (또는 `반영됨 · <커밋>`) 으로 바꿔 주세요.**')
    A('이 파일은 main 에 병합되면 Actions 가 다시 만듭니다 (`.github/workflows/fixes-report.yml`). 그래야 다음에 또 고치지 않습니다.')
    return '\n'.join(L) + '\n'


def pin_check():
    """이 파일(과 docs/FIX-FORMAT.md)의 sha256 이 tools/fixes.pin 에 적힌 것과 같은지. 네트워크를 쓰지 않습니다."""
    import hashlib
    here = Path(__file__).resolve()
    pin = here.with_name('fixes.pin')
    try:
        lines = dict(l.split(':', 1) for l in pin.read_text(encoding='utf-8').splitlines() if ':' in l)
        src = lines['source'].strip()
        checks = [('tools/fixes.py', here, lines['sha256'].strip()),
                  # 형식 문서도 한 벌입니다 (QA-tool tools/fixes/FIX-FORMAT.md) — 줄이 없으면 건너뛰지 않고 실패합니다
                  ('docs/FIX-FORMAT.md', here.parent.parent / 'docs' / 'FIX-FORMAT.md', lines['format_sha256'].strip())]
        if not all(c[2] for c in checks):
            raise KeyError('빈 값')
    except (OSError, KeyError):
        print('tools/fixes.pin 이 없거나 틀렸습니다 (source: · sha256: · format_sha256: 세 줄이 모두 있어야 합니다)')
        return 1
    bad = 0
    for name, path, want in checks:
        try:
            got = hashlib.sha256(path.read_bytes().replace(b'\r\n', b'\n')).hexdigest()
        except OSError:
            print('%s 를 읽지 못했습니다' % name)
            bad = 1
            continue
        if got != want:
            print('%s 가 원본(%s)과 다릅니다 — 손으로 고친 것이 있습니다.\n'
                  '  기대 %s\n  실제 %s\n'
                  '  원본을 고쳐 QA-tool 에 올리고, 받아 온 뒤 tools/fixes.pin 을 새로 적으세요. '
                  '(저장소만의 규칙은 docs/FIX-FORMAT.local.md 에 적습니다)' % (name, src, want, got))
            bad = 1
    if not bad:
        print('%s 는 %s 와 같습니다' % (' · '.join(c[0] for c in checks), src))
    return bad


def main():
    p = argparse.ArgumentParser(description='이슈의 「고칠 것」을 읽어 냅니다')
    p.add_argument('--repo', default=None, help='owner/name (비우면 tools/fixes.config.json 의 default_repo)')
    p.add_argument('--from', dest='from_file', help='미리 받아 둔 이슈 JSON')
    p.add_argument('--todo', action='store_true', help='바로 반영할 것만')
    p.add_argument('--json', action='store_true')
    p.add_argument('--report', action='store_true', help='docs/FIXES.md 를 다시 만듭니다')
    p.add_argument('--pin-check', action='store_true', help='이 파일이 tools/fixes.pin 의 원본과 같은지')
    a = p.parse_args()
    if a.pin_check:
        sys.exit(pin_check())
    a.repo = a.repo or _load_config()      # 설정 파일은 기본 저장소가 정말 필요할 때만 읽습니다 (--help · --pin-check · --repo 는 없어도 됩니다)

    items = collect(a.repo, a.from_file)
    if a.report and _STALE:     # 빠진 채로 FIXES.md 를 덮어쓰지 않습니다
        sys.exit('이슈 #%s 가 아직 목록에 없어 FIXES.md 를 다시 만들지 않았습니다. 잠시 뒤 다시 돌려 주세요.'
                 % ', #'.join(map(str, _STALE)))

    if a.report:
        out = ROOT / 'docs' / 'FIXES.md'
        out.parent.mkdir(exist_ok=True)
        out.write_text(report(items, a.repo), encoding='utf-8')
        print('%s — 전체 %d · 바로 반영 %d' % (out, len(items), len([x for x in items if todo(x)])))
        return

    if a.todo:
        items = [x for x in items if todo(x)]

    if a.json:
        print(json.dumps(items, ensure_ascii=False, indent=2))
        return

    print('\n%s · 고칠 것 %d 건 (→ 는 바로 반영 가능)\n' % (a.repo, len(items)))
    print(table(items))


if __name__ == '__main__':
    main()
