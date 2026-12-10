import { readonly, ref } from 'vue';
export type HostPlatform = 'ios'|'android'|'harmony'|'web';
export interface HostEnvironment { isShell: boolean; isApp: boolean; platform: HostPlatform; theme: 'light'|'dark'|null; }
function read(): HostEnvironment {
  if (typeof document === 'undefined') return { isShell:false, isApp:false, platform:'web', theme:null };
  const root = document.documentElement;
  const platform = root.dataset.mpShellPlatform || '';
  const isShell = Boolean(platform || root.dataset.mpShellSurface || root.dataset.mpShellViewport);
  const theme = root.dataset.mpShellTheme === 'light' || root.dataset.mpShellTheme === 'dark' ? root.dataset.mpShellTheme : null;
  return { isShell, isApp:isShell || 'MoviePilotNative' in window, platform: platform === 'ios' || platform === 'android' || platform === 'harmony' ? platform : 'web', theme };
}
const environment = ref<HostEnvironment>(read());
if (typeof window !== 'undefined' && typeof MutationObserver === 'function') new MutationObserver(() => { environment.value = read(); }).observe(document.documentElement, { attributes:true, attributeFilter:['data-mp-shell-platform','data-mp-shell-surface','data-mp-shell-theme','data-mp-shell-viewport'] });
export const hostEnvironment = readonly(environment);
export function useHostEnvironment() { return { host: hostEnvironment }; }
