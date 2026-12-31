"""Shared parser for official usage panels and cached legacy snapshots."""
import re
import unicodedata


def parse_quota(txt: str) -> dict:
    """Parse English, traditional Chinese and simplified Chinese usage text."""
    normalized = unicodedata.normalize('NFKC', txt or '')
    lines = [ln.strip() for ln in normalized.splitlines() if ln.strip()]
    # Avoid unrelated account/profile text before the Usage section.
    start = next((i + 1 for i, ln in enumerate(lines)
                  if ln.lower() in ('usage', '用量', '使用量', '使用情况', '使用情況')), 0)
    lines = lines[start:]
    end = next((i for i, ln in enumerate(lines)
                if ln.lower() in ('language', '语言', '語言')), len(lines))
    lines = lines[:end]
    out: dict = {'raw': '\n'.join(lines[:40])}
    for ln in lines:
        if re.fullmatch(r'.{0,60}?(?:\s+plan|計劃|计划|方案|免费版|免費版|专业版|專業版|高级版)', ln, re.I):
            out['plan'] = ln
            break
    text = '\n'.join(lines)
    reset = re.search(r'Weekly limit resets?\s*(?:on|:)?\s*([^\n]+)', text, re.I)
    if not reset:
        reset = re.search(
            r'(?:每(?:週|周|星期)|週|周)(?:上限|限額|限额|額度|额度)'
            r'(?:重設|重置)(?:時間|时间)?\s*[:：]?\s*([^\n]+)', text)
    if not reset:
        reset = re.search(
            r'(?:每(?:週|周|星期)|週|周)(?:上限|限額|限额|額度|额度)'
            r'(?:會|会|將|将)?(?:於|于|在)\s*([^\n]+?)\s*(?:重設|重置)', text)
    if not reset:
        reset = re.search(r'(\d{1,2}\s*月\s*\d{1,2}\s*日)\s*(?:重设|重設|重置)',text)
    if reset:
        out['weekly_reset'] = reset.group(1).strip()

    extra_at = next((i for i, ln in enumerate(lines) if re.match(
        r'^(?:(?:Additional|Extra)\s+(?:tokens|usage|credits)|(?:額外|额外)(?:的)?(?:使用额度|使用額度|用量|额度|額度|词元|詞元|符元|符記|代幣|代币|令牌|憑證|凭证|tokens))',
        ln, re.I)), len(lines))

    def percentage(line):
        m = re.search(r'(\d+(?:\.\d+)?)\s*%\s*(?:used\b|已(?:使)?用)', line, re.I)
        if not m:
            m = re.search(r'已(?:使)?用\s*(\d+(?:\.\d+)?)\s*%', line)
        if not m:
            return None
        value = float(m.group(1))
        if not 0 <= value <= 100:
            return None
        return int(value) if value.is_integer() else value

    for ln in lines[:extra_at]:
        value = percentage(ln)
        if value is not None:
            out['weekly_used_pct'] = value
            break
    for idx, ln in enumerate(lines[extra_at:],extra_at):
        value = percentage(ln)
        if value is not None:
            out['extra_used_pct'] = value
            left = re.search(r'\(([^)]+)\)', ' '.join(lines[idx:idx+2]))
            if left:
                out['extra_left'] = left.group(1).strip()
            break
    if re.search(r'Never expires|永不過期|永不过期', text, re.I):
        out['extra_expires'] = 'never'
    # A plan label alone is not a successful quota read. Preserve old cache.
    out['found'] = 'weekly_used_pct' in out
    return out

