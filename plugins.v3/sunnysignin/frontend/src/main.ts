import { createApp } from 'vue'
import AppPage from './components/AppPage.vue'
import './styles.css'
createApp(AppPage, { api: (window as any).MoviePilotNative?.api, pluginId: 'SunnySignin' }).mount('#app')
