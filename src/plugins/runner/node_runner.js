#!/usr/bin/env node
// Plugin Node Runner v1: Flowerie <-> Node.js 插件（独立子进程，stdin/stdout JSON Lines）
//
// 用法（由 PluginRuntime 启动）: node node_runner.js --dir <plugin_dir> --entry index.js --plugin-id xxx
//
// 协议与 python_runner.py 完全一致：
//   Flowerie -> runner: {"id":1,"method":"initialize|event|health|shutdown","params":{...}}
//   runner -> Flowerie: {"id":1,"result":{...}} | {"id":N,"error":"..."}
//   插件动作（阻塞等待响应）: {"id":99,"method":"action","params":{"action":...,"payload":{...}}}
//
// 插件契约：module.exports = { on_startup(ctx, api), on_message(event, api), ... }
// 钩子可以是同步或 async；返回 None / {type,...} / [{type,...}, ...] 或 Promise 包裹的以上值。
// 插件无法 require Flowerie 内部模块（独立进程 + 只注入插件目录 require 路径）。

'use strict';

const fs = require('fs');
const path = require('path');
const readline = require('readline');

const PROTOCOL_VERSION = '1';
const OPTIONAL_METHODS = [
  'context.get', 'config.get', 'config.set', 'permission.check',
  'storage.get', 'storage.set', 'storage.delete', 'storage.list',
  'webui.page', 'webui.action', 'webui.asset',
  'plugin.call', 'plugin.event', 'plugin.cancel',
];
const CAPABILITY_GROUPS = {
  context: ['context.get'],
  config: ['config.get', 'config.set'],
  permission: ['permission.check'],
  storage: ['storage.get', 'storage.set', 'storage.delete', 'storage.list'],
  webui: ['webui.page', 'webui.action', 'webui.asset'],
  plugin: ['plugin.call', 'plugin.event', 'plugin.cancel'],
};
const STORAGE_KEY_RE = /^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$/;
const MAX_STORAGE_KEYS = 200;
const MAX_STORAGE_VALUE_BYTES = 64 * 1024;
const MAX_CONFIG_KEYS = 64;
const MAX_CONFIG_VALUE_BYTES = 8 * 1024;
const ACTION_ID_BASE = 1000000;
const ENGINE_ID_BASE = 2000000;

function normalizeCapabilities(raw) {
  let items = raw;
  if (raw && typeof raw === 'object' && !Array.isArray(raw)) {
    items = Object.keys(raw).filter((k) => raw[k]);
  }
  if (!Array.isArray(items)) return [];
  const out = new Set();
  for (const item of items) {
    const name = String(item || '').trim();
    if (OPTIONAL_METHODS.includes(name)) out.add(name);
    else if (CAPABILITY_GROUPS[name]) {
      for (const m of CAPABILITY_GROUPS[name]) out.add(m);
    }
  }
  return Array.from(out).sort();
}

function jsonSize(value) {
  return Buffer.byteLength(JSON.stringify(value === undefined ? null : value), 'utf8');
}

function parseArgs(argv) {
  const out = { dir: null, entry: 'plugin.js', pluginId: 'unknown' };
  for (let i = 0; i < argv.length; i++) {
    if (argv[i] === '--dir') out.dir = argv[++i];
    else if (argv[i] === '--entry') out.entry = argv[++i];
    else if (argv[i] === '--plugin-id') out.pluginId = argv[++i];
  }
  return out;
}

class PluginApi {
  constructor(sendAction, pluginId, sendEngine, runner = null) {
    this._sendAction = sendAction;
    this._sendEngine = sendEngine;
    this.pluginId = pluginId;
    this._runner = runner;
  }
  context_get() {
    return this._sendEngine('context.get', {}).then((res) => (
      res && typeof res === 'object' && res.result && typeof res.result === 'object'
        ? res.result : res));
  }
  context_info() { return this.context_get(); }
  permission_check(permission) {
    return this._sendEngine('permission.check', { permission })
      .then((res) => Boolean(res && res.granted));
  }
  config_get(keys = null) {
    if (this._runner) {
      return this._runner._opConfigGet(keys).then((res) => (res && res.values) || {});
    }
    return this._sendEngine('config.get', {}).then((res) => (res && res.values) || {});
  }
  config_set(values) {
    if (this._runner) return Promise.resolve(this._runner._opConfigSet(values));
    return this._sendEngine('config.set', { values });
  }
  storage_get(key) {
    if (!this._runner) return Promise.resolve(null);
    const res = this._runner._storageGet(key);
    if (res && res.ok) return Promise.resolve(res.value === undefined ? null : res.value);
    if (res && res.error) return Promise.reject(new Error(res.error));
    return Promise.resolve(null);
  }
  storage_set(key, value) {
    if (!this._runner) return Promise.resolve({ ok: false, error: 'runner 不可用' });
    return Promise.resolve(this._runner._storageSet(key, value));
  }
  storage_delete(key) {
    if (!this._runner) return Promise.resolve({ ok: false, error: 'runner 不可用' });
    return Promise.resolve(this._runner._storageDelete(key));
  }
  storage_list(prefix = '') {
    if (!this._runner) return Promise.resolve([]);
    const res = this._runner._storageList(prefix);
    if (res && res.ok) return Promise.resolve(res.keys || []);
    if (res && res.error) return Promise.reject(new Error(res.error));
    return Promise.resolve([]);
  }
  plugin_call(target, method, params = {}, timeout = 5000) {
    return this._sendEngine('plugin.call', { target, method, params, timeout, route: 'auto' })
      .then((res) => {
        if (res && res.ok === true) {
          return Object.prototype.hasOwnProperty.call(res, 'result') ? res.result : undefined;
        }
        const err = res && res.error;
        let code = 'PLUGIN_ERROR';
        let message = 'plugin.call failed';
        let data = {};
        if (err && typeof err === 'object') {
          code = String(err.code || code);
          message = String(err.message || message);
          data = (err.data && typeof err.data === 'object') ? err.data : {};
        } else if (err !== undefined) {
          message = String(err);
        }
        const error = new Error(code + ': ' + message);
        error.code = code;
        error.data = data;
        throw error;
      });
  }
  plugin_emit(name, payload = {}) {
    return this._sendEngine('plugin.emit', { name, payload });
  }
  plugin_cancel(requestId, reason = '') {
    return this._sendEngine('plugin.cancel', { request_id: requestId, reason });
  }
  send_message(payload) { return this._sendAction('send_message', payload); }
  send_private_message(payload) { return this._sendAction('send_private_message', payload); }
  get_group(payload) { return this._sendAction('get_group', payload); }
  get_user(payload) { return this._sendAction('get_user', payload); }
  get_memory(payload) { return this._sendAction('get_memory', payload); }
  write_memory(payload) { return this._sendAction('write_memory', payload); }
  http_request(payload) { return this._sendAction('http_request', payload); }
  profile_get(payload = {}) { return this._sendAction('profile_get', payload); }
  profile_set_section(payload = {}) { return this._sendAction('profile_set_section', payload); }
  profile_delete(payload = {}) { return this._sendAction('profile_delete', payload); }
  web_search(payload = {}) { return this._sendAction('web_search', payload); }
  knowledge_list(payload = {}) { return this._sendAction('knowledge_list', payload); }
  persona_resolve(payload = {}) { return this._sendAction('persona_resolve', payload); }
  nickname_resolve(payload = {}) { return this._sendAction('nickname_resolve', payload); }
  qzone_history(payload = {}) { return this._sendAction('qzone_history', payload); }
  qzone_rights(payload = {}) { return this._sendAction('qzone_rights', payload); }
  reminder_policy(payload = {}) { return this._sendAction('reminder_policy', payload); }
  automation_status(payload = {}) { return this._sendAction('automation_status', payload); }
  schedule_register(payload = {}) { return this._sendAction('schedule_register', payload); }
  schedule_cancel(payload = {}) { return this._sendAction('schedule_cancel', payload); }
  schedule_list(payload = {}) { return this._sendAction('schedule_list', payload); }
  qzone_publish(payload = {}) { return this._sendAction('qzone_publish', payload); }
  qzone_delete(payload = {}) { return this._sendAction('qzone_delete', payload); }
  user_history(payload) { return this._sendAction('user_history', payload); }
  get_group_members(payload) { return this._sendAction('get_group_members', payload); }
  group_ban(payload) { return this._sendAction('group_ban', payload); }
  group_kick(payload) { return this._sendAction('group_kick', payload); }
  group_admin(payload) { return this._sendAction('group_admin', payload); }
  group_whole_ban(payload) { return this._sendAction('group_whole_ban', payload); }
  group_rename(payload) { return this._sendAction('group_rename', payload); }
  group_card(payload) { return this._sendAction('group_card', payload); }
  group_title(payload) { return this._sendAction('group_title', payload); }
  digest_get(payload = {}) { return this._sendAction('digest_get', payload); }
  blossom_search(payload = {}) { return this._sendAction('memory_semantic', payload); }
  knowledge_get(payload = {}) { return this._sendAction('knowledge_get', payload); }
  knowledge_delete(payload = {}) { return this._sendAction('knowledge_delete', payload); }
  knowledge_clear(payload = {}) { return this._sendAction('knowledge_clear', payload); }
  persona_bind(payload = {}) { return this._sendAction('persona_bind', payload); }
  persona_unbind(payload = {}) { return this._sendAction('persona_unbind', payload); }
  persona_get(payload = {}) { return this._sendAction('persona_get', payload); }
  persona_delete(payload = {}) { return this._sendAction('persona_delete', payload); }
  persona_set_global(payload = {}) { return this._sendAction('persona_set_global', payload); }
  nickname_list(payload = {}) { return this._sendAction('nickname_list', payload); }
  group_prompt_get(payload = {}) { return this._sendAction('group_prompt_get', payload); }
  group_prompt_set(payload = {}) { return this._sendAction('group_prompt_set', payload); }
  group_prompt_reset(payload = {}) { return this._sendAction('group_prompt_reset', payload); }
  group_rules_get(payload = {}) { return this._sendAction('group_rules_get', payload); }
  group_rules_set(payload = {}) { return this._sendAction('group_rules_set', payload); }
  private_memory_clear(payload = {}) { return this._sendAction('private_memory_clear', payload); }
  web_fetch(payload = {}) { return this._sendAction('web_fetch', payload); }
  global_prompt_set(payload = {}) { return this._sendAction('global_prompt_set', payload); }
  profile_clear(payload = {}) { return this._sendAction('profile_clear', payload); }
  persona_list(payload = {}) { return this._sendAction('persona_list', payload); }
  private_policy(payload = {}) { return this._sendAction('private_policy', payload); }
  automation_tasks(payload = {}) { return this._sendAction('automation_tasks', payload); }
  global_prompt_get(payload = {}) { return this._sendAction('global_prompt_get', payload); }
  global_prompt_reset(payload = {}) { return this._sendAction('global_prompt_reset', payload); }
  sticker_search(payload = {}) { return this._sendAction('sticker_search', payload); }
  sticker_send(payload = {}) { return this._sendAction('sticker_send', payload); }
  knowledge_match(payload = {}) { return this._sendAction('knowledge_match', payload); }
  knowledge_add(payload = {}) { return this._sendAction('knowledge_add', payload); }
  knowledge_update(payload = {}) { return this._sendAction('knowledge_update', payload); }
  profile_list(payload = {}) { return this._sendAction('profile_list', payload); }
  nickname_set(payload = {}) { return this._sendAction('nickname_set', payload); }
  private_users(payload = {}) { return this._sendAction('private_users', payload); }
  private_allowlist_set(payload = {}) { return this._sendAction('private_allowlist_set', payload); }
  automation_set_flags(payload = {}) { return this._sendAction('automation_set_flags', payload); }
  persona_create(payload = {}) { return this._sendAction('persona_create', payload); }
  persona_update(payload = {}) { return this._sendAction('persona_update', payload); }
  mcp_resource(payload = {}) { return this._sendAction('mcp_resource', payload); }
  mcp_prompt(payload = {}) { return this._sendAction('mcp_prompt', payload); }
  group_notice_send(payload = {}) { return this._sendAction('group_notice_send', payload); }
  group_notice_get(payload = {}) { return this._sendAction('group_notice_get', payload); }
  group_notice_update(payload = {}) { return this._sendAction('group_notice_update', payload); }
  group_notice_delete(payload = {}) { return this._sendAction('group_notice_delete', payload); }
  group_files(payload = {}) { return this._sendAction('group_files', payload); }
  group_files_in(payload = {}) { return this._sendAction('group_files_in', payload); }
  group_file_url(payload = {}) { return this._sendAction('group_file_url', payload); }
  group_file_upload(payload = {}) { return this._sendAction('group_file_upload', payload); }
  group_file_rename(payload = {}) { return this._sendAction('group_file_rename', payload); }
  group_file_delete(payload = {}) { return this._sendAction('group_file_delete', payload); }
  group_file_move(payload = {}) { return this._sendAction('group_file_move', payload); }
  group_folder_create(payload = {}) { return this._sendAction('group_folder_create', payload); }
  group_folder_delete(payload = {}) { return this._sendAction('group_folder_delete', payload); }
  group_folder_rename(payload = {}) { return this._sendAction('group_folder_rename', payload); }
  friend_remark(payload = {}) { return this._sendAction('friend_remark', payload); }
  friend_delete(payload = {}) { return this._sendAction('friend_delete', payload); }
  friend_detail(payload = {}) { return this._sendAction('friend_detail', payload); }
  user_poke(payload = {}) { return this._sendAction('user_poke', payload); }
  user_forward(payload = {}) { return this._sendAction('user_forward', payload); }
  group_forward(payload = {}) { return this._sendAction('group_forward', payload); }
  group_invite(payload = {}) { return this._sendAction('group_invite', payload); }
  web_search_options(payload = {}) { return this._sendAction('web_search', payload); }
  log(level, message) { return this._sendAction('log', { level, message }); }
}

class PluginRunner {
  constructor(args) {
    this.pluginDir = path.resolve(args.dir || '.');
    this.entry = args.entry || 'plugin.js';
    this.pluginId = args.pluginId || 'unknown';
    this.module = null;
    this._reqId = 0;
    this._engineId = 0;
    this._pending = new Map(); // id -> {resolve, timer}
    this._queue = Promise.resolve();
    this._cancelled = new Set();
    this._lastDispatchError = '';
    this.dataDir = path.join(this.pluginDir, 'data');
    try { fs.mkdirSync(this.dataDir, { recursive: true }); } catch (e) { /* ignore */ }
    this.rl = null;
    this.api = new PluginApi((a, p) => this.sendAction(a, p), this.pluginId,
                             (op, args) => this.sendEngine(op, args), this);
  }

  emit(obj) {
    process.stdout.write(JSON.stringify(obj) + '\n');
  }

  error(reqId, message) {
    this.emit({ id: reqId, error: String(message).slice(0, 800) });
  }

  // 插件 API：发 action 请求等待响应（Promise 由行分发器 resolve）
  _requestPending(myId, frame, timeoutMs, timeoutResult) {
    return new Promise((resolve) => {
      const timer = setTimeout(() => {
        if (this._pending.has(myId)) {
          this._pending.delete(myId);
          resolve(timeoutResult);
        }
      }, timeoutMs);
      if (timer.unref) timer.unref();
      this._pending.set(myId, { resolve, timer });
      this.emit(frame);
    });
  }

  sendAction(action, payload) {
    this._reqId += 1;
    const myId = ACTION_ID_BASE + this._reqId;
    return this._requestPending(
      myId,
      { id: myId, method: 'action', params: { action, payload: payload || {} } },
      30000,
      { ok: false, error: 'action timeout' },
    );
  }

  sendEngine(op, args) {
    this._engineId += 1;
    const myId = ENGINE_ID_BASE + this._engineId;
    return this._requestPending(
      myId,
      { id: myId, method: 'engine', params: { op: String(op || ''), args: args || {} } },
      10000,
      { ok: false, error: 'engine timeout' },
    );
  }

  async sendActionSafe(action, payload) {
    try {
      return await this.sendAction(action, payload);
    } catch (e) {
      return { ok: false, error: String(e && e.message ? e.message : e) };
    }
  }

  _storageDir() {
    const d = path.join(this.dataDir, 'storage');
    fs.mkdirSync(d, { recursive: true });
    return d;
  }

  _storagePath(key) {
    const k = String(key || '');
    if (!STORAGE_KEY_RE.test(k)) throw new Error('存储键非法（字母数字开头 ≤64，允许 . _ -）');
    return path.join(this._storageDir(), k + '.json');
  }

  _storageGet(key) {
    try {
      const p = this._storagePath(key);
      if (!fs.existsSync(p)) return { ok: true, value: null };
      return { ok: true, value: JSON.parse(fs.readFileSync(p, 'utf8')) };
    } catch (e) {
      return { ok: false, error: '读取失败: ' + (e && e.message ? e.message : e) };
    }
  }

  _storageSet(key, value) {
    try {
      const p = this._storagePath(key);
      if (jsonSize(value) > MAX_STORAGE_VALUE_BYTES) {
        return { ok: false, error: '值超过 ' + MAX_STORAGE_VALUE_BYTES + ' 字节上限' };
      }
      const dir = this._storageDir();
      const keys = fs.readdirSync(dir).filter((f) => f.endsWith('.json'));
      if (keys.length >= MAX_STORAGE_KEYS && !fs.existsSync(p)) {
        return { ok: false, error: '存储键数量超过 ' + MAX_STORAGE_KEYS + ' 上限' };
      }
      const tmp = p + '.tmp';
      fs.writeFileSync(tmp, JSON.stringify(value), 'utf8');
      fs.renameSync(tmp, p);
      return { ok: true, size: jsonSize(value) };
    } catch (e) {
      return { ok: false, error: '写入失败: ' + (e && e.message ? e.message : e) };
    }
  }

  _storageDelete(key) {
    try {
      const p = this._storagePath(key);
      if (!fs.existsSync(p)) return { ok: true, deleted: false };
      fs.unlinkSync(p);
      return { ok: true, deleted: true };
    } catch (e) {
      return { ok: false, error: '删除失败: ' + (e && e.message ? e.message : e) };
    }
  }

  _storageList(prefix) {
    try {
      const dir = this._storageDir();
      const out = [];
      for (const name of fs.readdirSync(dir).sort()) {
        if (!name.endsWith('.json')) continue;
        const key = name.slice(0, -5);
        if (prefix && !key.startsWith(String(prefix))) continue;
        out.push(key);
      }
      return { ok: true, keys: out.slice(0, MAX_STORAGE_KEYS) };
    } catch (e) {
      return { ok: false, error: String(e && e.message ? e.message : e) };
    }
  }

  _configPath() { return path.join(this.dataDir, 'config.json'); }

  _configOverlay(forWrite = false) {
    try {
      const data = JSON.parse(fs.readFileSync(this._configPath(), 'utf8'));
      if (!data || typeof data !== 'object' || Array.isArray(data)) {
        throw new Error('配置文件应为 JSON 对象');
      }
      return data;
    } catch (e) {
      if (e && e.code === 'ENOENT') return {};
      if (forWrite) throw e;
      return {};
    }
  }

  async _opConfigGet(keys) {
    const res = await this.sendEngine('config.get', {});
    let values = res && res.ok && res.values && typeof res.values === 'object' ? res.values : {};
    values = Object.assign({}, this._configOverlay(), values);
    if (Array.isArray(keys) && keys.length) {
      const wanted = new Set(keys.map(String));
      values = Object.fromEntries(Object.entries(values).filter(([k]) => wanted.has(k)));
    }
    return { ok: true, values };
  }

  _opConfigSet(values) {
    if (!values || typeof values !== 'object' || Array.isArray(values)) {
      return { ok: false, error: 'config.set 需要 values 对象' };
    }
    let overlay;
    try { overlay = this._configOverlay(true); } catch (e) {
      return { ok: false, error: '无法读取原配置: ' + (e && e.message ? e.message : e) };
    }
    for (const [rawKey, v] of Object.entries(values)) {
      const key = String(rawKey);
      if (!STORAGE_KEY_RE.test(key)) return { ok: false, error: '配置键非法: ' + key };
      if (jsonSize(v) > MAX_CONFIG_VALUE_BYTES) {
        return { ok: false, error: '配置值超过 ' + MAX_CONFIG_VALUE_BYTES + ' 字节上限: ' + key };
      }
      overlay[key] = v;
    }
    if (Object.keys(overlay).length > MAX_CONFIG_KEYS) {
      return { ok: false, error: '配置键数量超过 ' + MAX_CONFIG_KEYS + ' 上限' };
    }
    try {
      fs.writeFileSync(this._configPath(), JSON.stringify(overlay), 'utf8');
    } catch (e) {
      return { ok: false, error: '写入失败: ' + (e && e.message ? e.message : e) };
    }
    return { ok: true, saved: Object.keys(values).map(String).sort() };
  }

  _emitWebui(reqId, res) {
    if (res && typeof res === 'object' && res.__error__) {
      this.emit({ id: reqId, result: { ok: false, error: String(res.__error__) } });
      return;
    }
    if (typeof res === 'string') {
      this.emit({ id: reqId, result: { ok: true, html: res } });
      return;
    }
    if (res && typeof res === 'object') {
      if (res.ok === false) {
        this.emit({ id: reqId, result: { ok: false, error: String(res.error || '插件返回 ok=false') } });
        return;
      }
      const payload = { ok: true };
      for (const key of ['html', 'view', 'vars', 'context', 'message', 'content_type', 'body',
        'base64', 'config_set', 'storage_set']) {
        if (Object.prototype.hasOwnProperty.call(res, key)) payload[key] = res[key];
      }
      this.emit({ id: reqId, result: payload });
      return;
    }
    if (res === null || res === undefined) {
      this.emit({ id: reqId, result: { ok: false, error: '插件未实现该 WebUI 钩子（返回 None）' } });
      return;
    }
    this.emit({ id: reqId, result: { ok: false, error: 'WebUI 钩子返回了非法类型: ' + typeof res } });
 }

  loadModule() {
    const entryPath = path.join(this.pluginDir, this.entry);
    if (!fs.existsSync(entryPath)) return `入口文件不存在: ${this.entry}`;
    try {
      const stat = fs.lstatSync(entryPath);
      if (stat.isSymbolicLink()) return '入口文件不能是符号链接';
      if (path.resolve(entryPath).indexOf(this.pluginDir + path.sep) !== 0) return '入口路径越界';
      // 清空 require 缓存（每次 initialize 重新加载）
      delete require.cache[require.resolve(entryPath)];
      this.module = require(entryPath);
      return null;
    } catch (e) {
      return `插件加载失败: ${e && e.message ? e.message : e}`;
    }
  }

  async callHook(name, ...args) {
    if (!this.module) return null;
    const hook = this.module[name];
    if (typeof hook !== 'function') return null;
    try {
      let result = await hook(...args);
      return result;
    } catch (e) {
      return { __error__: String(e && e.message ? e.message : e) };
    }
  }

  normalizeActions(result) {
    if (!result) return [];
    if (Array.isArray(result)) {
      return result.filter((x) => x && typeof x === 'object' && !x.__error__)
        .map((x) => Object.assign({}, x));
    }
    if (typeof result === 'object') {
      if (result.__error__) return [];
      return [Object.assign({}, result)];
    }
    return [];
  }

  _recordHookError(result) {
    if (result && typeof result === 'object' && !Array.isArray(result) && result.__error__) {
      this._lastDispatchError = String(result.__error__);
      return;
    }
    if (Array.isArray(result)) {
      for (const item of result) {
        if (item && typeof item === 'object' && item.__error__) {
          this._lastDispatchError = String(item.__error__);
          break;
        }
      }
    }
  }

  async dispatchEvent(event, payload) {
    this._lastDispatchError = '';
    const eventObj = Object.assign({ event, plugin_id: this.pluginId }, payload || {});
    let hookName = null;
    if (event === 'message') hookName = 'on_message';
    else if (event === 'group_message') hookName = 'on_group_message';
    else if (event === 'command') hookName = 'on_command';
    else if (event === 'notice') hookName = 'on_notice';
    else if (event === 'request') hookName = 'on_request';
    else if (event === 'lifecycle') hookName = 'on_lifecycle';
    else if (event === 'schedule') hookName = 'on_schedule';
    if (hookName === null) {
      const derived = 'on_' + String(event || '').toLowerCase().replace(/[^a-z0-9_]/g, '_');
      const generic = await this.callHook(derived, eventObj, this.api);
      if (generic === null || generic === undefined) {
        const fallback = await this.callHook('on_event', eventObj, this.api);
        this._recordHookError(fallback);
        return this.normalizeActions(fallback);
      }
      this._recordHookError(generic);
      return this.normalizeActions(generic);
    }
    if (typeof this.module[hookName] !== 'function') return [];
    const result = await this.callHook(hookName, eventObj, this.api);
    this._recordHookError(result);
    return this.normalizeActions(result);
  }

  // 行分发：响应行立即 resolve pending；请求行异步入队处理（绝不阻塞读循环）
  onLine(line) {
    let msg;
    try {
      msg = JSON.parse(line);
    } catch (e) {
      return;
    }
    if (msg && typeof msg.id === 'number' && this._pending.has(msg.id)) {
      const p = this._pending.get(msg.id);
      this._pending.delete(msg.id);
      if (p.timer) clearTimeout(p.timer);
      p.resolve(msg.result || { ok: false, error: 'empty result' });
      return;
    }
    if (msg && typeof msg.id === 'number' && msg.method) {
      // 可重入入站请求：钩子 await api.* 等待引擎响应时，插件间 CALL/EVENT/CANCEL 与
      // WebUI/health 必须能立即处理，否则 A→B→A 或取消请求会被排在同一队列后死锁。
      const reentrant = ['plugin.call', 'plugin.event', 'plugin.cancel', 'health',
        'webui.page', 'webui.action', 'webui.asset'].includes(msg.method);
      if (reentrant) {
        this.handle(msg).catch((e) => this.error(msg.id, `runner 异常: ${e && e.message ? e.message : e}`));
      } else {
        this._queue = this._queue
          .then(() => this.handle(msg))
          .catch((e) => this.error(msg.id, `runner 异常: ${e && e.message ? e.message : e}`));
      }
    }
  }

  async _handlePluginComm(reqId, method, params) {
    if (method === 'plugin.cancel') {
      const rid = String(params.request_id || '');
      if (rid) {
        this._cancelled.add(rid);
        if (this._cancelled.size > 256) this._cancelled.clear();
      }
      this.emit({ id: reqId, result: { ok: true, cancelled: Boolean(rid) } });
      return;
    }
    if (method === 'plugin.call') {
      const rid = String(params.request_id || '');
      if (rid && this._cancelled.has(rid)) {
        this._cancelled.delete(rid);
        this.emit({ id: reqId, result: { ok: false, error: { code: 'CANCELLED', message: '调用已被取消', data: {} } } });
        return;
      }
      const want = String(params.method || '');
      const handlers = this.module && this.module.handlers && typeof this.module.handlers === 'object'
        ? this.module.handlers : null;
      let handler = handlers ? handlers[want] : null;
      if (typeof handler !== 'function' && this.module && typeof this.module[want] === 'function') {
        handler = this.module[want];
      }
      if (typeof handler !== 'function') {
        this.emit({ id: reqId, result: { ok: false, error: { code: 'METHOD_NOT_FOUND', message: '插件未暴露方法: ' + want, data: { method: want } } } });
        return;
      }
      const res = await this.callHookRaw(handler, params, this.api);
      if (res && typeof res === 'object' && res.__error__) {
        this.emit({ id: reqId, result: { ok: false, error: { code: 'PLUGIN_ERROR', message: String(res.__error__), data: {} } } });
      } else {
        this.emit({ id: reqId, result: { ok: true, result: res === undefined ? null : res } });
      }
      return;
    }
    if (method === 'plugin.event') {
      const name = String(params.name || '');
      const generic = await this.callHook('on_plugin_event', name, params.payload || {}, params, this.api);
      const handled = generic && !generic.__error__ ? 1 : 0;
      this.emit({ id: reqId, result: { ok: true, handled } });
      return;
    }
    this.error(reqId, `未知方法: ${method}`);
  }

  async callHookRaw(fn, ...args) {
    try {
      return await fn(...args);
    } catch (e) {
      return { __error__: String(e && e.message ? e.message : e) };
    }
  }

  async handle(msg) {
    const reqId = msg.id;
    const method = msg.method;
    const params = msg.params || {};
    if (method === 'initialize') {
      const err = this.loadModule();
      if (err) { this.error(reqId, err); return; }
      const ctx = Object.assign({
        plugin_id: this.pluginId, plugin_dir: this.pluginDir,
        data_dir: this.dataDir, api_version: '1',
      }, params.context || {});
      const hookErr = await this.callHook('on_startup', ctx, this.api);
      if (hookErr && hookErr.__error__) { this.error(reqId, `on_startup 异常: ${hookErr.__error__}`); return; }
      const declared = this.module && this.module.PLUGIN_CAPABILITIES;
      const caps = declared === undefined || declared === null
        ? normalizeCapabilities(OPTIONAL_METHODS)
        : normalizeCapabilities(declared);
      this.emit({ id: reqId, result: {
        ok: true, api_version: '1', protocol_version: PROTOCOL_VERSION, capabilities: caps,
      } });
    } else if (method === 'event') {
      const event = params.event || '';
      const actions = await this.dispatchEvent(event, params.payload || {});
      const result = { actions };
      if (this._lastDispatchError) result.error = this._lastDispatchError;
      this.emit({ id: reqId, result });
    } else if (method === 'context.get') {
      this.emit({ id: reqId, result: await this.sendEngine('context.get', {}) });
    } else if (method === 'permission.check') {
      this.emit({ id: reqId, result: await this.sendEngine('permission.check', { permission: params.permission || '' }) });
    } else if (method === 'config.get') {
      this.emit({ id: reqId, result: await this._opConfigGet(params.keys) });
    } else if (method === 'config.set') {
      this.emit({ id: reqId, result: this._opConfigSet(params.values) });
    } else if (method === 'storage.get') {
      this.emit({ id: reqId, result: this._storageGet(params.key) });
    } else if (method === 'storage.set') {
      this.emit({ id: reqId, result: this._storageSet(params.key, params.value) });
    } else if (method === 'storage.delete') {
      this.emit({ id: reqId, result: this._storageDelete(params.key) });
    } else if (method === 'storage.list') {
      this.emit({ id: reqId, result: this._storageList(params.prefix) });
    } else if (method === 'webui.page') {
      const page = params.page && typeof params.page === 'object' ? params.page : {};
      const context = params.context && typeof params.context === 'object' ? params.context : {};
      if (typeof this.module.webui_render === 'function') {
        this._emitWebui(reqId, await this.callHook('webui_render', page, context));
      } else if (typeof this.module.webui_page === 'function') {
        this._emitWebui(reqId, await this.callHook('webui_page',
          String(page.id || ''), String(params.action || 'get'), page, context));
      } else {
        this._emitWebui(reqId, null);
      }
    } else if (method === 'webui.action') {
      const page = params.page && typeof params.page === 'object' ? params.page : {};
      const form = params.form && typeof params.form === 'object' ? params.form : {};
      const context = params.context && typeof params.context === 'object' ? params.context : {};
      if (typeof this.module.webui_action === 'function') {
        this._emitWebui(reqId, await this.callHook('webui_action', page,
          String(params.action || ''), form, context));
      } else {
        this._emitWebui(reqId, null);
      }
    } else if (method === 'webui.asset') {
      if (typeof this.module.webui_asset === 'function') {
        this._emitWebui(reqId, await this.callHook('webui_asset', String(params.path || '')));
      } else {
        this._emitWebui(reqId, null);
      }
    } else if (method === 'plugin.call' || method === 'plugin.event' || method === 'plugin.cancel') {
      await this._handlePluginComm(reqId, method, params);
    } else if (method === 'hook') {
      const hookName = String(params.name || '');
      if (!/^[a-z_][a-z0-9_]{0,63}$/.test(hookName)) { this.error(reqId, 'hook 名非法'); return; }
      const res = await this.callHook(hookName, ...(Array.isArray(params.args) ? params.args : []));
      if (res && typeof res === 'object' && res.__error__) {
        this.emit({ id: reqId, result: { ok: false, error: String(res.__error__) } });
      } else {
        this.emit({ id: reqId, result: { ok: true, result: res === undefined ? null : res } });
      }
    } else if (method === 'health') {
      const hookResult = await this.callHook('health_check', { plugin_id: this.pluginId }, this.api);
      if (hookResult && hookResult.__error__) {
        this.emit({ id: reqId, result: { ok: false, error: hookResult.__error__ } });
      } else {
        this.emit({ id: reqId, result: { ok: true } });
      }
    } else if (method === 'shutdown') {
      await this.callHook('on_shutdown', { plugin_id: this.pluginId }, this.api);
      this.emit({ id: reqId, result: { ok: true } });
    } else {
      this.error(reqId, `未知方法: ${method}`);
    }
  }

  async run() {
    this.rl = readline.createInterface({ input: process.stdin, terminal: false });
    this.rl.on('line', (line) => {
      if (!line || !line.trim()) return;
      this.onLine(line.trim());
    });
    await new Promise((resolve) => {
      this.rl.on('close', resolve);
      process.stdin.on('end', resolve);
    });
    await this._queue.catch(() => {});
    try { this.rl.close(); } catch (e) { /* ignore */ }
    return 0;
  }
}

if (require.main === module) {
  const args = parseArgs(process.argv.slice(2));
  const runner = new PluginRunner(args);
  runner.run().then((code) => process.exit(code));
}

module.exports = { PluginRunner, PluginApi };
