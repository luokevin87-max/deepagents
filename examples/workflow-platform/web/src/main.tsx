import { StrictMode } from 'react';
import { createRoot } from 'react-dom/client';
import { PlatformApp } from './platform/platform-app';

const container = document.getElementById('root');
if (!container) {
  throw new Error('未找到 #root 挂载节点');
}
createRoot(container).render(
  <StrictMode>
    <PlatformApp />
  </StrictMode>,
);
