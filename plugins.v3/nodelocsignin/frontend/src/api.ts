import type { HostApi, PluginConfig, Workbench } from './types';

export const DEFAULT_CONFIG: PluginConfig = {
  enabled: false, notify: true, onlyonce: false, cookie: '', user_agent: '',
  timeout: 30, use_proxy: false, time_zone: 'Asia/Shanghai', cron: '0 8 * * *', history_days: 30,
};
export function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}
export function pluginPath(id: string, suffix = ''): string { return `plugin/${encodeURIComponent(id)}${suffix}`; }
export function errorMessage(error: unknown): string { return error instanceof Error ? error.message : String(error || '请求失败'); }
export function cloneConfig(value?: PluginConfig): PluginConfig { return JSON.parse(JSON.stringify({ ...DEFAULT_CONFIG, ...value })); }

function unwrap(value: unknown): unknown {
  let result = value;
  if (isRecord(result) && 'status' in result && 'data' in result) result = result.data;
  if (isRecord(result) && result.success === true && 'data' in result) result = result.data;
  if (isRecord(result) && 'code' in result) {
    if (result.code !== 0) throw new Error(String(result.msg || result.message || '操作失败'));
    return result.data ?? result;
  }
  return result;
}
export async function request(api: HostApi, method: 'get'|'post'|'put', path: string, payload?: Record<string, unknown>): Promise<unknown> {
  const fn = method === 'get' ? api.get : method === 'post' ? api.post : api.put;
  if (!fn) throw new Error(`宿主未提供 ${method.toUpperCase()} API`);
  const response = method === 'get' ? await api.get!(path) : await fn.call(api, path, payload ?? {});
  return unwrap(response);
}
export function configFromResponse(value: unknown): PluginConfig {
  if (!isRecord(value)) return {};
  if (isRecord(value.data)) return configFromResponse(value.data);
  if (isRecord(value.model)) return { ...(value.model as PluginConfig) };
  if (isRecord(value.config)) return { ...(value.config as PluginConfig) };
  return { ...(value as PluginConfig) };
}
export async function loadConfig(api: HostApi, id: string): Promise<PluginConfig> {
  const [form, current] = await Promise.all([
    request(api, 'get', `plugin/form/${encodeURIComponent(id)}`),
    request(api, 'get', pluginPath(id)),
  ]);
  return { ...DEFAULT_CONFIG, ...configFromResponse(form), ...configFromResponse(current) };
}
export async function saveConfig(api: HostApi, id: string, config: PluginConfig): Promise<void> {
  await request(api, 'put', pluginPath(id), config as Record<string, unknown>);
}
export async function loadWorkbench(api: HostApi, id: string): Promise<Workbench> {
  const value = await request(api, 'get', pluginPath(id, '/workbench'));
  return isRecord(value) ? value as Workbench : {};
}
export async function runSignin(api: HostApi, id: string): Promise<unknown> {
  return request(api, 'post', pluginPath(id, '/signin'));
}
