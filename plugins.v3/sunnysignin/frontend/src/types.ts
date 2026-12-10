export interface HostApi { get?: (path:string)=>Promise<unknown>; post?: (path:string,payload?:Record<string,unknown>)=>Promise<unknown>; put?: (path:string,payload:Record<string,unknown>)=>Promise<unknown> }
export interface Session {
  username?:string; level?:string; uid?:number|null; email?:string; userClass?:number|null;
  points?:number|null; todayPoints?:number|null; seedPoints?:number|null; seedBonus?:number|null; ratio?:number|null;
  uploaded?:string; downloaded?:string; realUploaded?:string; realDownloaded?:string;
  seedingRatio?:number|null; seedingTime?:string; leechingTime?:string;
  seedingCount?:number|null; seedingSize?:string; invites?:number|null; temporaryInvites?:number|null;
  medalCount?:number|null; addedAt?:string; lastLogin?:string; lastAccess?:string;
  rainbowUntil?:string; vipUntil?:string; signIn?:boolean|null;
  days?:number|null; totalDays?:number|null; makeupCards?:number|null;
  checkedToday?:boolean|null; tokenValid?:boolean; error?:string; loginAt?:string; checkedAt?:string;
}
export interface StreakBonus { min_days?:number; bonus?:number }
export interface HistoryRow { time?:string; date?:string; status?:string; message?:string; points?:number|null; days?:number|null; totalDays?:number|null; makeupCards?:number|null; rank?:number|null; balance?:number|null; username?:string }
export interface CheckinState { completedDate?:string; completedAt?:number; lastCompletedDays?:number|null; failureCount?:number; skipRemaining?:number; lastRunAt?:number }
export interface Workbench { config?:Record<string,any>; enabled?:boolean; session?:Session; history?:HistoryRow[]; updated_at?:string; today?:string; checkin_state?:CheckinState; cron?:string }
