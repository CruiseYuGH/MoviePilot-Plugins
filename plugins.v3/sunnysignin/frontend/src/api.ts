import type { HostApi, Workbench } from './types'
export const EMPTY='—'
export function isRecord(v:unknown):v is Record<string,unknown>{return typeof v==='object'&&v!==null&&!Array.isArray(v)}
export function pluginPath(id:string,suffix=''){return `plugin/${encodeURIComponent(id)}${suffix}`}
export function errorMessage(e:unknown){return e instanceof Error?e.message:String(e||'请求失败')}
export function unwrap(value:unknown):unknown{let r=value;if(isRecord(r)&&'status'in r&&'data'in r)r=r.data;if(isRecord(r)&&r.success===true&&'data'in r)r=r.data;if(isRecord(r)&&'code'in r){if(r.code!==0)throw new Error(String(r.msg||r.message||'操作失败'));return r.data??r}return r}
export async function loadWorkbench(api:HostApi,id:string):Promise<Workbench>{const fn=api.get;if(!fn)throw new Error('宿主未提供 GET API');const value=unwrap(await fn(pluginPath(id,'/workbench')));return isRecord(value)?value as Workbench:{}}
export async function saveConfig(api:HostApi,id:string,config:Record<string,unknown>){const fn=api.put;if(!fn)throw new Error('宿主未提供 PUT API');await fn(pluginPath(id),config)}
export async function runNow(api:HostApi,id:string){const fn=api.post;if(!fn)throw new Error('宿主未提供 POST API');return unwrap(await fn(pluginPath(id,'/run')))}
export async function refreshData(api:HostApi,id:string){const fn=api.post;if(!fn)throw new Error('宿主未提供 POST API');return unwrap(await fn(pluginPath(id,'/refresh')))}
