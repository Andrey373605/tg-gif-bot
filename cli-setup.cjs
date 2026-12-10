#!/usr/bin/env node
'use strict';

// TylerTokens — автонастройка терминала для Claude Code.
//   PowerShell:      irm https://tyler-tokens.life/cli-setup.cjs -OutFile cli-setup.cjs; node cli-setup.cjs
//   Linux / macOS:   curl -fsSL https://tyler-tokens.life/cli-setup.cjs -o cli-setup.cjs && node cli-setup.cjs
//
// Скрипт ничего не пишет на диск и не меняет глобальные настройки (~/.claude, профиль shell, реестр):
// переменные ANTHROPIC_* передаются только дочернему процессу claude в текущей сессии терминала.
//
// Неинтерактивно: node cli-setup.cjs --key sk-... [--model ID] [--test "промпт"] [--launch] [--print-env] [--base URL]

const readline = require('node:readline');
const http = require('node:http');
const https = require('node:https');
const { spawn, spawnSync } = require('node:child_process');

const BAKED_BASE = "https://tyler-tokens.life";
const IS_WIN = process.platform === 'win32';

// ---------- Аргументы ----------
function parseArgs(argv) {
  const out = {};
  for (let i = 0; i < argv.length; i++) {
    const a = argv[i];
    if (!a.startsWith('--')) continue;
    const [k, inline] = a.slice(2).split('=', 2);
    const next = argv[i + 1];
    if (inline !== undefined) out[k] = inline;
    else if (next !== undefined && !next.startsWith('--')) out[k] = argv[++i];
    else out[k] = true;
  }
  return out;
}
const args = parseArgs(process.argv.slice(2));
const BASE = String(args.base || process.env.TYLERTOKENS_BASE_URL || process.env.TOKIFY_BASE_URL || (BAKED_BASE.startsWith('__') ? 'http://localhost:3000' : BAKED_BASE)).replace(/\/+$/, '');

// ---------- Оформление ----------
const useColor = process.stdout.isTTY && !process.env.NO_COLOR;
const paint = (code) => (s) => (useColor ? `\x1b[${code}m${s}\x1b[0m` : String(s));
const c = {
  bold: paint('1'),
  dim: paint('2'),
  red: paint('31'),
  green: paint('32'),
  yellow: paint('33'),
  blue: paint('34'),
  magenta: paint('35'),
  cyan: paint('36'),
  violet: paint('38;5;141'),
};
const line = (s = '') => process.stdout.write(`${s}\n`);
const fmt = (n) => Math.round(Number(n) || 0).toString().replace(/\B(?=(\d{3})+(?!\d))/g, ' ');
const millions = (n) => {
  const m = (Number(n) || 0) / 1e6;
  return `${m >= 100 ? Math.round(m) : m.toFixed(m >= 10 ? 1 : 2).replace(/\.?0+$/, '')}M`;
};
const mask = (k) => (k.length > 16 ? `${k.slice(0, 10)}…${k.slice(-4)}` : '***');

// ---------- Ввод ----------
// Когда stdin — не терминал (ответы переданы через pipe), строки приходят разом, и readline
// теряет те, что пришли до вызова question(). Поэтому складываем их в очередь; конец ввода = выход.
const PIPED = !process.stdin.isTTY;
const queued = [];
let waiter = null;
let stdinEnded = false;
process.stdin.on('end', () => { stdinEnded = true; });
const inputDone = () => stdinEnded && !queued.length;

let rl = null;
function openRl() {
  if (!rl) {
    rl = readline.createInterface({ input: process.stdin, output: PIPED ? undefined : process.stdout, terminal: !PIPED });
    rl.on('SIGINT', () => {
      line('\n' + c.dim('Выход.'));
      process.exit(0);
    });
    if (PIPED) {
      const wake = (v) => {
        const w = waiter;
        waiter = null;
        if (w) w(v);
        else if (v != null) queued.push(v);
      };
      rl.on('line', wake);
      rl.on('close', () => { stdinEnded = true; wake(null); });
    }
  }
  return rl;
}
function closeRl() {
  if (rl) {
    rl.close();
    rl = null;
  }
}

function ask(question, def = '', secret = false) {
  if (PIPED) {
    return new Promise((resolve) => {
      process.stdout.write(question);
      const done = (ans) => {
        const v = (ans || '').trim();
        line(v ? (secret ? '*'.repeat(Math.min(v.length, 60)) : v) : c.dim(def ? `(${def})` : ''));
        resolve(v || def);
      };
      openRl();
      if (queued.length) return done(queued.shift());
      if (stdinEnded) return done(null);
      waiter = done;
    });
  }
  return new Promise((resolve) => {
    if (stdinEnded) return resolve(def);
    const r = openRl();
    const onClose = () => resolve(def);
    r.once('close', onClose);
    r.question(question, (ans) => {
      r.off('close', onClose);
      resolve(ans.trim() || def);
    });
  });
}

// Ввод ключа со звёздочками вместо символов.
function askSecret(question) {
  if (PIPED) return ask(question, '', true);
  return new Promise((resolve) => {
    const r = openRl();
    const orig = r._writeToOutput;
    let muted = false;
    r._writeToOutput = (s) => {
      if (!muted) return orig.call(r, s);
      if (/\r|\n/.test(s)) return orig.call(r, '\n');
      orig.call(r, `\r${question}${'*'.repeat(Math.min(r.line.length, 60))}`);
    };
    r.question(question, (ans) => {
      r._writeToOutput = orig;
      resolve(ans.trim());
    });
    muted = true;
  });
}

// ---------- HTTP ----------
function request(method, path, { key, body, onData } = {}) {
  return new Promise((resolve, reject) => {
    let url;
    try {
      url = new URL(path, BASE + '/');
    } catch {
      return reject(new Error(`Некорректный адрес шлюза: ${BASE}`));
    }
    if (url.protocol !== 'http:' && url.protocol !== 'https:') return reject(new Error(`Адрес шлюза должен начинаться с http:// или https://: ${BASE}`));
    const transport = url.protocol === 'https:' ? https : http;
    const payload = body ? JSON.stringify(body) : null;
    const headers = { accept: onData ? 'text/event-stream' : 'application/json', 'user-agent': 'tylertokens-cli-setup/1.0' };
    if (key) headers['x-api-key'] = key;
    if (payload) {
      headers['content-type'] = 'application/json';
      headers['content-length'] = Buffer.byteLength(payload);
      headers['anthropic-version'] = '2023-06-01';
    }
    const req = transport.request(url, { method, headers }, (res) => {
      res.setEncoding('utf8');
      let text = '';
      const streaming = onData && res.statusCode === 200 && /event-stream/.test(res.headers['content-type'] || '');
      res.on('data', (chunk) => (streaming ? onData(chunk) : (text += chunk)));
      res.on('end', () => {
        let json = null;
        try { json = text ? JSON.parse(text) : null; } catch { /* не JSON */ }
        resolve({ status: res.statusCode, headers: res.headers, json, text });
      });
      res.on('error', reject);
    });
    req.setTimeout(10 * 60 * 1000, () => req.destroy(new Error('таймаут запроса')));
    req.on('error', (err) => {
      const code = err.code || err.message;
      reject(new Error(code === 'ECONNREFUSED' ? `Шлюз ${BASE} не отвечает (ECONNREFUSED). Запустите сервер: npm start` : `Ошибка соединения с ${BASE}: ${code}`));
    });
    if (payload) req.write(payload);
    req.end();
  });
}

const errText = (r) => r.json?.error?.message || r.json?.message || (typeof r.json?.error === 'string' ? r.json.error : '') || r.text || `HTTP ${r.status}`;

// ---------- Ключ и модели ----------
async function verifyKey(key) {
  const r = await request('GET', '/api/check', { key });
  if (r.status !== 200 || !r.json?.ok) throw new Error(errText(r));
  return r.json.key;
}

function printKey(k) {
  const pct = Math.max(0, Math.min(100, Number(k.remaining_percent) || 0));
  const width = 30;
  const filled = Math.round((pct / 100) * width);
  const bar = c.violet('█'.repeat(filled)) + c.dim('░'.repeat(width - filled));
  const s = k.stats || {};
  line();
  line(`  ${c.green('✔')} Ключ ${c.bold(k.key_masked)} — ${c.bold(k.name)}`);
  line(`  План            ${k.plan === 'Pro' ? c.magenta('Pro') : c.cyan('Standard')}${k.active ? '' : c.red('  (отключён)')}`);
  line(`  Остаток пакета  ${c.bold(millions(k.remaining_tokens))} из ${millions(k.total_quota)}  ${bar} ${pct.toFixed(1)}%`);
  line(`  Бонус           ${c.green('+' + millions(k.bonus_tokens))}   ·   доступно всего ${c.bold(millions(k.available_tokens))}`);
  line(`  Лимиты          ${k.limits?.rpm_limit} RPM · ${fmt(k.limits?.rpd_limit)} RPD`);
  line(c.dim(`  Запросов ${fmt(s.total_requests)} · токенов ${millions(s.total_tokens)} · кэш ${millions(s.cached_tokens)} · сегодня ${fmt(s.requests_today)} · за месяц ${millions(s.monthly_spend)}`));
  line();
}

async function loadModels() {
  const r = await request('GET', '/v1/models');
  if (r.status !== 200 || !Array.isArray(r.json?.data)) throw new Error(`Не удалось получить список моделей: ${errText(r)}`);
  return r.json.data;
}

function printModels(models, current) {
  line(c.bold('  Модели:'));
  models.forEach((m, i) => {
    const mark = m.id === current ? c.green('●') : ' ';
    const kind = m.modality === 'text' ? '' : c.yellow(` [${m.modality === 'image' ? 'фото' : 'видео'}]`);
    line(`  ${mark} ${String(i + 1).padStart(2)}. ${m.id.padEnd(24)} ${c.dim(String(m.context_label || '').padEnd(9))}${kind}`);
  });
}

async function chooseModel(models, current) {
  printModels(models, current);
  const ans = await ask(`\n  Номер или ID модели [${current}]: `, current);
  const n = Number(ans);
  if (Number.isInteger(n) && n >= 1 && n <= models.length) return models[n - 1].id;
  const found = models.find((m) => m.id === ans);
  if (found) return found.id;
  line(c.yellow(`  Модель «${ans}» не найдена, оставляю ${current}`));
  return current;
}

// ---------- Стрим-тест ----------
async function streamTest(key, model, prompt) {
  line(c.dim(`\n  POST ${BASE}/v1/messages  · model=${model} · stream=true`));
  line(c.dim('  ' + '─'.repeat(60)));
  process.stdout.write('  ');
  const order = [];
  const pushOrder = (t) => {
    const last = order[order.length - 1];
    if (last && last.t === t) last.n++;
    else order.push({ t, n: 1 });
  };
  let usage = {};
  let stop = null;
  let buf = '';
  let errMsg = null;
  let toolInput = '';
  const t0 = Date.now();
  let first = 0;

  const onEvent = (event, data) => {
    pushOrder(event);
    let d;
    try { d = JSON.parse(data); } catch { return; }
    if (event === 'message_start') usage = { ...d.message?.usage };
    else if (event === 'content_block_start' && d.content_block?.type === 'tool_use') {
      process.stdout.write(c.yellow(`\n  [tool_use ${d.content_block.name}] `));
    } else if (event === 'content_block_delta') {
      if (!first) first = Date.now();
      if (d.delta?.type === 'text_delta') process.stdout.write(d.delta.text.replace(/\n/g, '\n  '));
      else if (d.delta?.type === 'input_json_delta') toolInput += d.delta.partial_json;
    } else if (event === 'content_block_stop' && toolInput) {
      process.stdout.write(c.yellow(toolInput));
      toolInput = '';
    } else if (event === 'message_delta') {
      usage = { ...usage, ...d.usage };
      stop = d.delta?.stop_reason;
    } else if (event === 'error') errMsg = d.error?.message || data;
  };

  const res = await request('POST', '/v1/messages', {
    key,
    body: { model, max_tokens: 1024, stream: true, messages: [{ role: 'user', content: prompt }] },
    onData: (chunk) => {
      buf += chunk.replace(/\r\n/g, '\n');
      let idx;
      while ((idx = buf.indexOf('\n\n')) !== -1) {
        const block = buf.slice(0, idx);
        buf = buf.slice(idx + 2);
        let event = 'message';
        const data = [];
        for (const l of block.split('\n')) {
          if (l.startsWith('event:')) event = l.slice(6).trim();
          else if (l.startsWith('data:')) data.push(l.slice(5).trimStart());
        }
        if (data.length) onEvent(event, data.join('\n'));
      }
    },
  });

  if (res.status !== 200) {
    line(c.red(`\n  ✖ HTTP ${res.status}: ${errText(res)}`));
    return false;
  }
  line();
  line(c.dim('  ' + '─'.repeat(60)));
  if (errMsg) line(c.red(`  ✖ Ошибка в потоке: ${errMsg}`));
  const summary = order.map((o) => (o.n > 1 ? `${o.t}×${o.n}` : o.t)).join(' → ');
  line(c.dim(`  События: ${summary}`));
  const ms = Date.now() - t0;
  line(`  ${c.green('✔')} stop_reason=${c.bold(stop || '—')} · input ${fmt(usage.input_tokens)} · output ${fmt(usage.output_tokens)}` +
    (usage.cache_read_input_tokens ? ` · cache_read ${fmt(usage.cache_read_input_tokens)}` : '') +
    c.dim(` · первый токен ${first ? first - t0 : '—'} мс · всего ${ms} мс`));
  if (res.headers['x-tokify-route']) line(c.dim(`  Маршрут: ${res.headers['x-tokify-route']}`));
  return !errMsg;
}

// ---------- Запуск Claude Code ----------
function findClaude() {
  const r = spawnSync(IS_WIN ? 'where' : 'command', IS_WIN ? ['claude'] : ['-v', 'claude'], { encoding: 'utf8', shell: !IS_WIN });
  return r.status === 0 ? String(r.stdout).split(/\r?\n/)[0].trim() : null;
}

function sessionEnv(key, model) {
  return { ANTHROPIC_BASE_URL: BASE, ANTHROPIC_API_KEY: key, ANTHROPIC_MODEL: model };
}

// В ~/.claude/settings.json может быть свой блок env (другой BASE_URL, токен, Bedrock/Vertex) —
// Claude Code применяет его поверх окружения процесса. Поэтому при запуске те же значения
// передаются ещё и через --settings: это настройки только этого запуска, файлы не меняются.
// Пустая строка = переменная выключена (чужой Bearer-токен и облачные провайдеры).
function launchOverrides(key, model) {
  return {
    ...sessionEnv(key, model),
    ANTHROPIC_AUTH_TOKEN: '',
    ANTHROPIC_SMALL_FAST_MODEL: model,
    ANTHROPIC_DEFAULT_OPUS_MODEL: model,
    ANTHROPIC_DEFAULT_SONNET_MODEL: model,
    ANTHROPIC_DEFAULT_HAIKU_MODEL: model,
    ANTHROPIC_DEFAULT_FABLE_MODEL: model,
    CLAUDE_CODE_USE_BEDROCK: '',
    CLAUDE_CODE_USE_VERTEX: '',
    CLAUDE_CODE_USE_FOUNDRY: '',
  };
}

// Аргументы для claude. На Windows запуск идёт через cmd (claude — это .cmd-обёртка), поэтому
// JSON экранируется по правилам CRT, а значения со спецсимволами cmd в командную строку не попадают.
function claudeArgs(key, model) {
  const json = JSON.stringify({ env: launchOverrides(key, model) });
  const args = ['--model', model, '--settings', json];
  if (!IS_WIN) return args;
  if (/[&|<>^%!()\s"]/.test(BASE + key + model)) return null;
  return args.map((a) => (/[\s"]/.test(a) ? `"${a.replace(/"/g, '\\"')}"` : a));
}

function printEnvCommands(key, model) {
  const env = sessionEnv(key, model);
  line(c.bold('\n  Переменные только для текущей сессии терминала (ничего не сохраняется):'));
  line(c.dim('  PowerShell:'));
  for (const [k, v] of Object.entries(env)) line(`    $env:${k}="${v}"`);
  line('    claude');
  line(c.dim('  bash / zsh:'));
  line(`    ${Object.entries(env).map(([k, v]) => `${k}="${v}"`).join(' ')} claude`);
  line(c.dim('  cmd.exe:'));
  for (const [k, v] of Object.entries(env)) line(`    set ${k}=${v}`);
  line('    claude');
  line(c.dim('  Если в ~/.claude/settings.json есть блок env с ANTHROPIC_*, он перекроет эти переменные —'));
  line(c.dim('  тогда запускайте через пункт 2: скрипт передаст их через --settings только для этого запуска.'));
  line();
}

function launchClaude(key, model) {
  return new Promise((resolve) => {
    const where = findClaude();
    if (!where) {
      line(c.red('\n  ✖ Команда claude не найдена в PATH.'));
      line('  Установите Claude Code: ' + c.bold(IS_WIN ? 'irm https://claude.ai/install.ps1 | iex' : 'curl -fsSL https://claude.ai/install.sh | bash'));
      line(c.dim('  или: npm install -g @anthropic-ai/claude-code'));
      printEnvCommands(key, model);
      return resolve(false);
    }
    // Окружение формируется только для дочернего процесса: глобальные файлы и профиль не трогаем.
    const env = { ...process.env };
    for (const [k, v] of Object.entries(launchOverrides(key, model))) {
      if (v) env[k] = v;
      else delete env[k];
    }
    const argv = claudeArgs(key, model);
    line(c.dim(`\n  Запускаю ${where}`));
    line(c.dim(`  ANTHROPIC_BASE_URL=${BASE} · ANTHROPIC_MODEL=${model} · ANTHROPIC_API_KEY=${mask(key)}`));
    if (argv) line(c.dim('  Те же значения переданы через --settings, чтобы env из ~/.claude/settings.json их не перекрыл.'));
    else line(c.yellow('  Значения содержат спецсимволы cmd — запуск без --settings, env из ~/.claude/settings.json может их перекрыть.'));
    line(c.dim('  Переменные действуют только внутри этого запуска. Выход из Claude Code — /exit или Ctrl+C дважды.\n'));
    closeRl();
    const child = IS_WIN
      ? spawn(['claude', ...(argv || [])].join(' '), { stdio: 'inherit', env, shell: true })
      : spawn('claude', argv || [], { stdio: 'inherit', env });
    child.on('error', (err) => {
      line(c.red(`  ✖ Не удалось запустить claude: ${err.message}`));
      resolve(false);
    });
    child.on('exit', (code) => {
      line(c.dim(`\n  Claude Code завершён (код ${code ?? 0}). Переменные сессии сброшены.`));
      resolve(true);
    });
  });
}

// ---------- Главный сценарий ----------
async function main() {
  line();
  line(c.violet(c.bold('  ◆ TylerTokens')) + c.dim(' — автонастройка Claude Code'));
  line(c.dim(`  Шлюз: ${BASE}`));

  const health = await request('GET', '/api/health').catch((err) => ({ error: err }));
  if (health.error) throw health.error;
  if (health.status !== 200) throw new Error(`Шлюз ответил HTTP ${health.status}`);
  line(c.green(`  ● Сервер онлайн`) + c.dim(` · v${health.json?.version} · моделей ${health.json?.models}`));

  let key = typeof args.key === 'string' ? args.key.trim() : (process.env.TYLERTOKENS_API_KEY || process.env.TOKIFY_API_KEY || '').trim();
  let info = null;
  for (let attempt = 0; attempt < 5 && !info; attempt++) {
    if (!key) key = await askSecret('\n  Вставьте API-ключ (sk-...): ');
    if (!key) {
      if (inputDone()) throw new Error('Ключ не передан.');
      continue;
    }
    try {
      info = await verifyKey(key);
    } catch (err) {
      line(c.red(`  ✖ ${err.message}`));
      if (args.key || PIPED) process.exit(1);
      key = '';
    }
  }
  if (!info) throw new Error('Не удалось проверить ключ.');
  printKey(info);

  const models = (await loadModels()).filter((m) => m.modality === 'text');
  let model = models.find((m) => m.id === args.model)?.id || null;
  if (args.model && !model) line(c.yellow(`  Модель ${args.model} не найдена.`));
  if (!model) {
    const def = (models.find((m) => m.id === 'claude-opus-5.5') || models[0]).id;
    model = args.model || args.test || args.launch || args['print-env'] ? def : await chooseModel(models, def);
  }
  line(`  Выбрана модель: ${c.bold(model)}`);

  // Неинтерактивные режимы
  if (args.test || args.launch || args['print-env']) {
    let ok = true;
    if (args['print-env']) printEnvCommands(key, model);
    if (args.test) ok = await streamTest(key, model, typeof args.test === 'string' ? args.test : 'Привет! Что ты умеешь?');
    if (args.launch) ok = await launchClaude(key, model);
    process.exit(ok ? 0 : 1);
  }

  for (;;) {
    line();
    line(c.bold('  Что дальше?'));
    line(`   ${c.violet('1')}  Стрим-тест /v1/messages`);
    line(`   ${c.violet('2')}  Запустить Claude Code через шлюз ${c.dim('(только эта сессия)')}`);
    line(`   ${c.violet('3')}  Показать команды для ручного запуска`);
    line(`   ${c.violet('4')}  Сменить модель ${c.dim(`(сейчас ${model})`)}`);
    line(`   ${c.violet('5')}  Обновить баланс ключа`);
    line(`   ${c.violet('0')}  Выход`);
    const choice = await ask('\n  Выбор [1]: ', inputDone() ? '0' : '1');
    try {
      if (choice === '1') {
        const prompt = await ask('  Промпт [Привет! Расскажи коротко, что ты умеешь]: ', 'Привет! Расскажи коротко, что ты умеешь');
        if (await streamTest(key, model, prompt)) {
          const k = await verifyKey(key);
          line(c.dim(`  Списано ${fmt(info.available_tokens - k.available_tokens)} токенов · доступно ${millions(k.available_tokens)}`));
          info = k;
        }
      } else if (choice === '2') {
        await launchClaude(key, model);
      } else if (choice === '3') {
        printEnvCommands(key, model);
      } else if (choice === '4') {
        model = await chooseModel(models, model);
        line(`  Выбрана модель: ${c.bold(model)}`);
      } else if (choice === '5') {
        info = await verifyKey(key);
        printKey(info);
      } else if (choice === '0' || choice.toLowerCase() === 'q') {
        break;
      } else {
        line(c.yellow('  Введите число от 0 до 5'));
      }
    } catch (err) {
      line(c.red(`  ✖ ${err.message}`));
    }
    if (inputDone() && choice !== '0') break;
  }
  closeRl();
  line(c.dim('\n  Готово. Глобальные настройки не изменялись.\n'));
}

main().catch((err) => {
  line(c.red(`\n  ✖ ${err.message}\n`));
  closeRl();
  process.exit(1);
});
