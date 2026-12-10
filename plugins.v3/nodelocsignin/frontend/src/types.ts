export interface HostApi {
  get?: (path: string) => Promise<unknown>;
  post?: (path: string, payload?: Record<string, unknown>) => Promise<unknown>;
  put?: (path: string, payload: Record<string, unknown>) => Promise<unknown>;
}
export interface PluginConfig {
  enabled?: boolean; notify?: boolean; onlyonce?: boolean; cookie?: string;
  user_agent?: string; timeout?: number; use_proxy?: boolean; time_zone?: string;
  cron?: string; history_days?: number;
}
export interface LastResult {
  date?: string; status?: string; message?: string; time?: string;
  today_points?: number; streak?: number; total?: number; username?: string;
}
export interface HistoryRow extends LastResult {}
export interface Workbench {
  last?: LastResult; history?: HistoryRow[]; enabled?: boolean; cron?: string;
  configured?: boolean; signed_today?: boolean; today?: string; username?: string;
  icon?: string; updated_at?: string;
}
