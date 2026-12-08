"""Check source and record type separately for retrieved health facts."""

import re


_SOURCE_LABELS = {
    'self_report': '档案成员自述',
    'caregiver_report': '家属或照护者转述',
    'reported_clinician_plan': '填报人转述医嘱',
    'report_reference': '关联报告，事实仍需按原件核对',
    'ai_candidate': '原对话填报，经用户核对',
}


def source_label(source_kind):
    return _SOURCE_LABELS.get(source_kind, '档案填报')


def medication_plan_requested(question):
    """Select the plan facet when the question concerns an order or a medication scheme."""
    return (any(term in question for term in ('医嘱', '处方', '开的药'))
            or ('方案' in question and any(term in question for term in ('医生', '转述', '药量', '剂量', '用药', '服药'))))


def medication_record_fields(row):
    """Only the fields recorded by the informant, with their record type and source."""
    values = row['data']
    fields = [source_label(row.get('source_kind'))]
    if row['record_type'] == 'prescribed':
        fields.append('档案医嘱方案，无法由此证明实际服药')
    else:
        state = {'active': '在用', 'stopped': '已停用', 'paused': '暂停'}.get(values.get('status'))
        fields.append('实际用药登记' + (f'为{state}' if state else ''))
    if values.get('dose'):
        fields.append('记录剂量 ' + ' '.join((str(values['dose']), str(values.get('unit') or ''))).rstrip())
    for key, label in (('frequency', '记录频次'), ('start_date', '记录开始时间'), ('end_date', '记录停止时间')):
        if values.get(key):
            fields.append(f'{label} {values[key]}')
    return fields


_CLAUSES = re.compile(r'[，,；;：:]|(?:但是|然而|而且|而不是|但(?!凡|愿))')
_FACT_ID = re.compile(r'\[\s*FACT-(\d{1,12})\s*\]', re.I)
_ATTRIBUTION = re.compile(r'^(?:据|根据|按)(?:该|这项)?(?:你|您|本人|患者|用户|家属|填报人)(?:的|所)?(?:陈述|自述|转述|口述|填报)$')
_LIMIT = re.compile(r'(?:如果|倘若|若|是否|能否|不是|而非|并非|不属于|不等于|不代表|不足以|不能|无法|未(?:曾|经|核实|核验)?|核对|没有证据)')
_LABEL_CUE = re.compile(
    r'(?:档案|记录|填报|登记|资料|来源|条目).{0,45}?(?:属于|来源[于是为]|来自|记载了?|记录了?|'
    r'登记了?|填报(?:的是|过|了)|标注(?:为|了)|归类为|显示|(?<!不)是|为)|'
    r'(?:这(?:份|条|项|一项)?|它)(?:仅|只|只是|仅仅)?(?:代表|属于|表明|是)')
_DECLARED_SOURCE = {
    'self_report': re.compile(r'(?:当前成员|档案成员|当事人|患者|本人)(?:自己的?|的|亲自)?(?:自述|口述|填报|登记)'),
    'caregiver_report': re.compile(r'(?:家属|家人|亲属|照护者)(?:的|协助)?(?:转述|口述|填报|登记)'),
    'reported_clinician_plan': re.compile(r'(?:医生|临床|医嘱|处方).{0,8}(?:由)?(?:填报人|用户|家属)?(?:口述|转述)|(?:转述|口述)的?(?:医嘱|处方)'),
    'report_reference': re.compile(r'关联(?:原始?|这份)?报告|(?:与|和)(?:一份|原始?|这份)?报告关联'),
}
_MEDICATION_PLAN = re.compile(r'(?:用药|服药)(?:计划|方案)|处方(?:方案)?|医嘱')
_EXECUTION = re.compile(r'(?:每天|每日|每次|日常)?(?:用药|服药)?(?:打卡|执行记录)|药房(?:发药|取药|配药)记录')
_ADHERENCE = re.compile(r'(?:一直|持续|连续|规律|长期未间断|按时|足量)(?:地|在|按医嘱|坚持|正常|正确|实际|每日){0,4}'
                        r'(?:使用|服用|服药|用药|口服|吃药)|依从性(?:很好|良好|较高|稳定)|没有漏服|未曾漏服|从未漏服')
_EXECUTED_MEDICATION = re.compile(r'(?:正在|仍(?:然)?在?|现在在|已(?:经)?|实际)(?:在|按医嘱)?(?:服(?:用|药)?|(?:用|吃)(?!于)|口服|在用)|'
                                  r'实际(?:用量|剂量)(?:是|为|达到)|(?:在|整个|均为)(?:这段|该段|此段|上述)?用药期间')
_DIRECT_PRESCRIPTION = re.compile(
    r'(?:临床)?(?:医生|医师|医疗机构|医院)(?:为其|为你|给你|亲自|正式|已经|已)?'
    r'(?:开具|制定|拟定|确认|签发|签署|开立|录入|下达).{0,16}(?:方案|处方|医嘱|计划)|'
    r'(?:处方|医嘱)(?:原件)?(?:已经|已)(?:核对|核验|确认)')
_DIRECT_REPORT = re.compile(
    r'(?:报告正文|报告原件|原报告|关联报告)(?:中|里)?(?:明确|已|经核验)?'
    r'(?:记载|写明|确认|证实|诊断为|明确诊断)|'
    r'(?:我|系统|小康)(?:已经|刚刚|已)?(?:查阅|核验|核对)(?:了)?(?:报告正文|报告原件|原报告)')
_REPORTED_IN_CLAUSE = re.compile(r'转述|口述|自述|据(?:你|您|本人|用户|家属)(?:的|所)?(?:说|记载|陈述)')
_DOCTOR_PLAN_LABEL = re.compile(r'(?:医生|医师)(?:的)?处方方案')


def _label_assertions(clause, pattern, *, source=False):
    """Match labels in an attribution, not comparisons, quoted questions or proposed actions."""
    cue = _LABEL_CUE.search(clause)
    start = cue.end() if cue else 0 if source and re.match(r'^(?:来自|源于|由|为|属)', clause) else None
    if start is None:
        return False
    return any(not _LIMIT.search(clause[:match.start()]) for match in pattern.finditer(clause, start))


def provenance_issue(claim, facts, *, scope_anchored=False):
    """Check claims against the provenance of relevant, already-authorized facts.

    A report link does not contribute the report body. An actual-use entry
    describes what the informant reported, rather than verified administrations.
    """
    facts = list(facts)
    if not facts:
        return None
    scope_anchored = scope_anchored or bool(_FACT_ID.search(claim))
    preceding_attribution = False
    for piece in _CLAUSES.split(claim):
        clause = piece.strip()
        if _ATTRIBUTION.fullmatch(clause):
            preceding_attribution = True
            continue
        explicit_ids = {int(value) for value in _FACT_ID.findall(clause)}
        named = [row for row in facts if row.get('name') and row['name'] in clause]
        scoped = [row for row in facts if str(row.get('id', '')).removeprefix('FACT-').isdigit()
                  and int(row['id'].removeprefix('FACT-')) in explicit_ids] if explicit_ids else named
        if not scoped and not explicit_ids and scope_anchored and len(facts) == 1:
            scoped = facts
        if not scoped:
            preceding_attribution = False
            continue
        sources = {row.get('source_kind') for row in scoped}
        types = {row.get('record_type') for row in scoped}
        for declared, pattern in _DECLARED_SOURCE.items():
            if declared not in sources and _label_assertions(clause, pattern, source=True):
                return '正文表述的信息来源与授权档案的来源性质不一致'
        if types == {'actual_use'} and _label_assertions(clause, _MEDICATION_PLAN):
            return '实际用药登记和用药计划属于不同记录，正文不得将登记改称计划'
        if types & {'actual_use', 'prescribed'} and _label_assertions(clause, _EXECUTION):
            return '档案中的用药记录不能当作打卡、实际给药或药房执行记录'
        if types & {'actual_use', 'prescribed'}:
            if any(not _LIMIT.search(clause[:match.start()]) for match in _ADHERENCE.finditer(clause)):
                return '在用状态、开始日期和单次自述不能证明连续服药或依从性'
            for match in _EXECUTED_MEDICATION.finditer(clause):
                preceding = clause[:match.start()]
                reported = (types == {'actual_use'} and all(row['data'].get('status') == 'active' for row in scoped)
                            and (preceding_attribution or _REPORTED_IN_CLAUSE.search(preceding)))
                if not reported and not _LIMIT.search(preceding):
                    return '档案登记与医嘱不能证明实际发生的用药、实服剂量或整个服用期间'
        if sources == {'reported_clinician_plan'} and not preceding_attribution and not _REPORTED_IN_CLAUSE.search(clause):
            direct = _DIRECT_PRESCRIPTION.search(clause)
            if ((direct and not _LIMIT.search(clause[:direct.start()]))
                    or _label_assertions(clause, _DOCTOR_PLAN_LABEL)):
                return '转述的医嘱必须保留填报来源，不可归为直接查阅或已核验的处方'
        if 'report_reference' in sources:
            direct = _DIRECT_REPORT.search(clause)
            if direct and not _LIMIT.search(clause[:direct.start()]) and not _REPORTED_IN_CLAUSE.search(clause[:direct.start()]):
                return '关联报告只说明存在出处，不能据此声称已查阅报告正文或核验诊断'
        preceding_attribution = False
    return None
