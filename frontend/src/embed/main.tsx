import React from 'react';
import ReactDOM from 'react-dom/client';
import { TooltipProvider } from '@/components/ui/tooltip';
import { AppToaster } from '@/lib/toast';
import EmbedPage from './EmbedPage';
import '../i18n';
import '../styles/globals.css';

// 独立嵌入入口：不挂 BrowserRouter / PrivateRoute / App，不读写登录 token，
// 避免未登录态触发主站外壳与 /login 跳转。嵌入令牌只活在 EmbedPage 内存中。
ReactDOM.createRoot(document.getElementById('root')!).render(
  <React.StrictMode>
    <TooltipProvider>
      <EmbedPage />
      <AppToaster />
    </TooltipProvider>
  </React.StrictMode>,
);
