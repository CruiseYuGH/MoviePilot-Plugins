import { defineConfig } from 'vite';
import vue from '@vitejs/plugin-vue';
import federation from '@originjs/vite-plugin-federation';

export default defineConfig({
  plugins: [
    vue(),
    federation({
      name: 'nodelocsign',
      filename: 'remoteEntry.js',
      exposes: {
        './AppPage': './src/components/AppPage.vue',
        './Config': './src/components/Config.vue',
        './Page': './src/components/Page.vue',
      },
      shared: ['vue'],
    }),
  ],
  build: { outDir: '../dist', emptyOutDir: true, target: 'esnext', cssCodeSplit: false },
});
