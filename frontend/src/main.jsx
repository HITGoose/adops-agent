import React, { useEffect, useRef, useState } from 'react';
import { createRoot } from 'react-dom/client';
import { request, stream, tokenRole } from './api';
import './styles.css';

const roles = { operator: '投放运营', optimizer: '投放优化师', reviewer: '审核员', legal: '法务合规', advertiser: '广告主' };
const nodes = { planner: '规划', retriever: '检索', evidence_check: '证据检查', checker: '裁决', generator: '建议生成', verifier: '核查', queue_review: '人工分流', human_decision: '人工裁决' };
const categories = { education: '教育培训', beauty: '美妆护肤', retail: '零售促销' };

function Icon({ name }) {
  const paths = {
    shield: 'M12 22s7-3.4 7-10V5l-7-3-7 3v7c0 6.6 7 10 7 10Z M9 12l2 2 4-4',
    file: 'M7 3h7l4 4v14H7z M14 3v5h5 M10 12h5 M10 16h5',
    chart: 'M4 18h16 M7 15v-4 M12 15V5 M17 15V8',
    upload: 'M12 16V4 M8 8l4-4 4 4 M5 16v4h14v-4',
    arrow: 'M5 12h14 M13 6l6 6-6 6',
    gear: 'M12 8a4 4 0 1 0 0 8 4 4 0 0 0 0-8Z M12 2v3m0 14v3M2 12h3m14 0h3M5 5l2 2m10 10 2 2M5 19l2-2M17 7l2-2',
  };
  return <svg aria-hidden="true" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.65" strokeLinecap="round" strokeLinejoin="round"><path d={paths[name]} /></svg>;
}

function Highlight({ quote, query }) {
  const matches = [...new Set((query?.match(/[a-z]+(?:-\d+)?|[\p{Script=Han}]{2,10}/giu) || [])
    .filter((term) => quote.includes(term)))].sort((a, b) => b.length - a.length).slice(0, 4);
  if (!matches.length) return <>{quote}</>;
  const expression = new RegExp(`(${matches.map((term) => term.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')).join('|')})`, 'g');
  return <>{quote.split(expression).map((part, index) => matches.includes(part) ? <mark key={index}>{part}</mark> : part)}</>;
}

function Evidence({ items, query, response, appeal }) {
  return <section className="panel" aria-labelledby="evidence-title">
    <header className="panel-heading"><span className="icon"><Icon name="file" /></span><div><h2 id="evidence-title">政策证据</h2><p>{items.length} 条匹配条款</p></div></header>
    <div className="panel-body evidence-list">
      {!items.length && <p className="empty">{response ? '本次查询未找到足够证据。' : '提交查询后，政策原文会显示在这里。'}</p>}
      {items.map((item) => <article className="clause" key={item.chunk_id}>
        <div className="clause-label"><span>{item.clause_no}</span><span>{item.policy_version}</span></div>
        <h3>{item.heading_path?.at(-1) || item.policy_code}</h3>
        <blockquote><Highlight quote={item.quote} query={query} /></blockquote>
        <p className="muted">{item.effective_from} 至 {item.effective_to || '现行'}</p>
        <p className="source" title={item.source_path}>{item.source_path}</p>
      </article>)}
      {appeal && <article className="clause"><h3>申诉历史证据</h3><p>政策版本 {appeal.policy_version}</p>
        {appeal.pack.citations.map((item) => <blockquote key={item.chunk_id}>{item.quote}</blockquote>)}
        <p className="muted">{appeal.pack.similar_cases?.length || 0} 条相似案例摘要</p>
        {appeal.pack.similar_cases?.map((item, index) => <p key={index}>{item.clause_ids.join('、')} · {item.policy_version}</p>)}
      </article>}
    </div>
  </section>;
}

function Audit({ response, audit, items }) {
  const total = audit.reduce((sum, item) => sum + item.token_cost, 0);
  const slowest = audit.reduce((max, item) => !max || max.latency_ms < item.latency_ms ? item : max, null);
  return <aside className="panel" aria-labelledby="audit-title">
    <header className="panel-heading"><span className="icon"><Icon name="chart" /></span><div><h2 id="audit-title">运行审计</h2><p>检索、耗时与护栏</p></div></header>
    <div className="panel-body audit-content">
      <div className="metrics"><div><small>命中证据</small><strong>{items.length}</strong></div><div><small>Token</small><strong>{audit.length ? total : '—'}</strong></div></div>
      {audit.length > 0 && <div className="timeline">
        <h3>节点耗时</h3>
        {audit.map((item, index) => <div className="timeline-row" key={index}>
          <span>{nodes[item.action] || item.action}</span><span className="numbers">{item.latency_ms} ms · {item.token_cost} Token</span>
          <span className="track"><i style={{ width: `${slowest.latency_ms ? 100 * item.latency_ms / slowest.latency_ms : 0}%` }} /></span>
        </div>)}
        {slowest && <p className="muted">耗时最长 · {nodes[slowest.action] || slowest.action}</p>}
      </div>}
      {items.some((item) => item.rerank_score != null) && <div className="scores"><h3>Rerank 分数</h3>
        {items.map((item) => <div key={item.chunk_id}><span>{item.clause_no}</span><span className="numbers">{item.rerank_score?.toFixed(3) || '—'}</span></div>)}
      </div>}
      {response && <dl className="audit-details"><div><dt>风险等级</dt><dd>{response.risk_level || '待判定'}</dd></div>
        <div><dt>业务护栏</dt><dd>{response.guardrail || response.error_code || (response.ticket_id ? '人工复核' : '未触发')}</dd></div>
        <div><dt>Trace ID</dt><dd className="numbers code-id">{response.trace_id}</dd></div>
        {response.ticket_id && <div><dt>工单号</dt><dd className="numbers code-id">{response.ticket_id}</dd></div>}</dl>}
    </div>
  </aside>;
}

function App() {
  const [token, setToken] = useState(() => sessionStorage.getItem('adops-token') || '');
  const role = tokenRole(token);
  const [settings, setSettings] = useState(!role);
  const [tokenDraft, setTokenDraft] = useState('');
  const [mode, setMode] = useState(role === 'legal' ? 'ask' : 'precheck');
  const [section, setSection] = useState('workbench');
  const [category, setCategory] = useState('');
  const [text, setText] = useState('');
  const [attachment, setAttachment] = useState(null);
  const [response, setResponse] = useState(null);
  const [previous, setPrevious] = useState(null);
  const [evidence, setEvidence] = useState([]);
  const [audit, setAudit] = useState([]);
  const [submitted, setSubmitted] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [appeal, setAppeal] = useState(null);
  const [statusRows, setStatusRows] = useState([]);
  const file = useRef(null);
  const controller = useRef(null);

  useEffect(() => () => controller.current?.abort(), []);

  async function run(compare) {
    if (!token) { setSettings(true); return; }
    if (!text.trim() || busy) return;
    const abort = new AbortController();
    controller.current = abort;
    setPrevious(compare ? response : null);
    setSubmitted(text);
    setBusy(true);
    setError('');
    setResponse(null);
    setEvidence([]);
    setAudit([]);
    setAppeal(null);
    const question = mode === 'ask';
    const field = question ? 'question' : attachment?.image ? 'image_description' : 'creative_text';
    let last;
    try {
      await stream(token, question ? '/policy/ask' : '/creative/precheck', { [field]: text, category: category || null }, (name, event) => {
        if (name === 'evidence') setEvidence(event.evidence);
        if (name === 'error') throw new Error('服务暂时不可用，请重新提交。');
        if (name === 'conclusion' || name === 'review') {
          last = event;
          setResponse(event);
          setEvidence(event.evidence || []);
        }
      }, abort.signal);
      if (!last) throw new Error('连接已结束，请重新提交。');
      if (last.session_id) {
        const detail = await request(token, `/sessions/${last.session_id}`);
        setAudit(detail.session.audit || []);
      }
    } catch (reason) { if (!abort.signal.aborted) setError(reason.message); }
    finally { setBusy(false); }
  }

  async function loadStatuses() {
    setSection('statuses');
    setError('');
    try {
      const result = await request(token, '/notifications');
      let tickets = [];
      if (['reviewer', 'optimizer', 'advertiser'].includes(role)) tickets = (await request(token, '/tickets')).items;
      setStatusRows([...tickets, ...result.items]);
    } catch (reason) { setError(reason.message); }
  }

  async function loadFile(event) {
    const selected = event.target.files[0];
    if (!selected) return;
    if (selected.type.startsWith('image/')) {
      setAttachment({ name: selected.name, image: true });
      setText('');
    } else {
      setText((await selected.text()).slice(0, 12000));
      setAttachment({ name: selected.name, image: false });
    }
    event.target.value = '';
  }

  async function makeAppeal() {
    setError('');
    try {
      setAppeal(await request(token, '/tickets/appeals', { session_id: response.session_id }));
    } catch (reason) { setError(reason.message); }
  }

  function connect(event) {
    event.preventDefault();
    const value = tokenDraft.trim();
    if (!roles[tokenRole(value)]) { setError('请输入有效的 AdOps 访问令牌。'); return; }
    sessionStorage.setItem('adops-token', value);
    setToken(value);
    if (tokenRole(value) === 'legal') setMode('ask');
    setResponse(null); setEvidence([]); setAudit([]); setStatusRows([]); setPrevious(null); setAppeal(null);
    setTokenDraft(''); setSettings(false); setError('');
  }

  return <>
    <header className="topbar"><div className="brand"><span className="brand-icon"><Icon name="shield" /></span><span>AdOps <small>合规平台</small></span></div>
      <nav aria-label="主导航"><button className={section === 'workbench' ? 'current' : ''} onClick={() => setSection('workbench')}>工作台</button>
        <button className={section === 'statuses' ? 'current' : ''} onClick={loadStatuses}>工单与通知</button></nav>
      <button className="access" onClick={() => setSettings(!settings)}><Icon name="gear" />{roles[role] || '访问设置'}</button>
    </header>
    <main className="workspace">
      <header className="intro"><h1>{section === 'workbench' ? '广告合规工作台' : '工单与通知'}</h1><p>{section === 'workbench' ? '预审投放素材，核对政策证据，追踪人工复核。' : '查看人工审核、巡检预警与申诉进度。'}</p></header>
      {settings && <form className="settings" onSubmit={connect}><label htmlFor="token">访问令牌</label><input id="token" type="password" autoComplete="off" value={tokenDraft} onChange={(event) => setTokenDraft(event.target.value)} />
        <button type="submit" className="primary">连接工作台</button></form>}
      {error && <p className="error" role="alert">{error}</p>}
      {section === 'workbench' ? <div className="columns">
        <section className="panel" aria-labelledby="submission-title">
          <header className="panel-heading"><span className="icon"><Icon name="shield" /></span><div><h2 id="submission-title">提交与结论</h2><p>素材预审或政策问答</p></div></header>
          <div className="panel-body">
            <div className="switch" aria-label="提交类型"><button className={mode === 'precheck' ? 'selected' : ''} disabled={busy || role === 'legal'} onClick={() => setMode('precheck')}>素材预审</button><button className={mode === 'ask' ? 'selected' : ''} disabled={busy} onClick={() => setMode('ask')}>政策问答</button></div>
            <form onSubmit={(event) => { event.preventDefault(); run(false); }}>
              <label htmlFor="category">投放类目</label><select id="category" value={category} onChange={(event) => setCategory(event.target.value)}><option value="">自动检索</option>
                {Object.entries(categories).map(([key, label]) => <option key={key} value={key}>{label}</option>)}</select>
              <label htmlFor="creative">{mode === 'ask' ? '政策问题' : attachment?.image ? '图片识别文字或描述' : '素材内容'}</label>
              <textarea id="creative" value={text} maxLength={mode === 'ask' ? 1000 : 12000} onChange={(event) => setText(event.target.value)}
                placeholder={mode === 'ask' ? '例如，教育广告可以展示学员成绩吗？' : attachment?.image ? '粘贴识别文字或填写图片中需要审核的内容' : '粘贴广告标题、正文或图片识别文字'} />
              <div className="form-actions">{mode === 'precheck' && <><input ref={file} type="file" accept=".txt,.md,image/*" hidden onChange={loadFile} />
                <button type="button" className="secondary" onClick={() => file.current.click()} disabled={busy}><Icon name="upload" />上传素材</button></>}
                <button className="primary" disabled={busy || !text.trim()}>{busy ? '检索与核查中…' : '提交' } <Icon name="arrow" /></button></div>
              {attachment && <p className="muted">{attachment.name}{attachment.image && ' · 以填写的文字提交'}</p>}
            </form>
            {response && <div className="result" role="status" aria-label="本次结论">
              <div className="result-title"><h3>{response.verdict || (response.answer ? '政策答复' : '交由人工核对')}</h3><span>{response.policy_version || '待匹配'}</span></div>
              {response.answer && <p className="answer">{response.answer}</p>}
              {response.ticket_id && <p className="review-status">人工审核中</p>}
              {response.error_code === 'NO_EVIDENCE' || response.guardrail === 'NO_EVIDENCE' ? <p>试着加入类目、具体宣传语或政策编号后重新提交。</p> : null}
              {previous && <p className="comparison">前次 {previous.verdict || '待核查'} {previous.policy_version || ''} → 本次 {response.verdict || '待核查'} {response.policy_version || ''}</p>}
              {response.suggestions?.length > 0 && <div className="suggestions"><h4>修改建议</h4>{response.suggestions.map((item, index) => <article key={index}>
                <p><strong>定位</strong> {item.position}</p><p><strong>改法</strong> {item.replacement || '删除这段表述'}</p>
                <button className="text-button" disabled={!text.includes(item.position)} onClick={() => setText(text.replace(item.position, item.replacement))}>应用修改</button>
              </article>)}</div>}
              <div className="result-actions">{mode === 'precheck' && <button className="secondary" disabled={busy || !text.trim()} onClick={() => run(true)}>重新预审</button>}
                {mode === 'precheck' && ['operator', 'optimizer', 'advertiser'].includes(role) && <button className="text-button" onClick={makeAppeal} disabled={Boolean(appeal)}>发起申诉</button>}
                {response.ticket_id && <button className="text-button" onClick={loadStatuses}>查看审核状态</button>}</div>
            </div>}
            {appeal && <div className="result"><h3>申诉处理中</h3><p className="numbers code-id">{appeal.ticket_id}</p></div>}
          </div>
        </section>
        <Evidence items={evidence} query={submitted} response={response} appeal={appeal} />
        <Audit response={response} audit={audit} items={evidence} />
      </div> : <section className="panel status-panel" aria-label="工单与通知">
        <header className="panel-heading"><span className="icon"><Icon name="file" /></span><div><h2>处理状态</h2><p>来自当前广告主范围</p></div><button className="secondary refresh" onClick={loadStatuses}>刷新</button></header>
        <div className="panel-body"><ul className="status-list">
          {response?.ticket_id && !statusRows.some((item) => item.id === response.ticket_id) && <li><strong>人工审核中</strong><span className="numbers">{response.ticket_id}</span></li>}
          {appeal && !statusRows.some((item) => item.id === appeal.ticket_id) && <li><strong>申诉处理中</strong><span className="numbers">{appeal.ticket_id}</span></li>}
          {statusRows.map((item) => <li key={item.id}><strong>{item.type || (item.kind === 'inspection_warning' ? '巡检预警' : item.kind === 'appeal_decided' ? '申诉已裁决' : '任务提醒')}</strong>
            <span>{item.status || item.message}</span><span className="numbers">{item.reference_id || item.id}</span></li>)}
        </ul>{!statusRows.length && !response?.ticket_id && !appeal && <p className="empty">目前没有待查看的工单或通知。</p>}</div>
      </section>}
    </main>
  </>;
}

createRoot(document.getElementById('root')).render(<App />);
