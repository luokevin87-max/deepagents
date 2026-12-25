import { afterEach } from 'vitest';
import { cleanup } from '@testing-library/react';
import '@testing-library/jest-dom/vitest';

// vitest 未开启 globals，RTL 的自动 cleanup 不会生效，这里显式注册，
// 避免每个用例挂载的编辑器 DOM 累积。
afterEach(() => {
  cleanup();
});

/**
 * jsdom 环境补齐 FlowGram 渲染所需的浏览器 API。
 *
 * 清单（与 Day-0 报告 1 一致）：
 * - `ResizeObserver`：`@flowgram.ai/renderer` 的 FlowRendererResizeObserver 无条件
 *   `new ResizeObserver(...)`，jsdom 未实现，需桩替身（不触发回调即可，
 *   节点尺寸在测试中不依赖真实布局）。
 * - `Element.prototype.scrollIntoView`：jsdom 未实现，FlowGram 滚动定位会调用。
 */

class ResizeObserverStub {
  observe(): void {
    // 测试不依赖尺寸变化回调。
  }

  unobserve(): void {
    // no-op
  }

  disconnect(): void {
    // no-op
  }
}

if (typeof globalThis.ResizeObserver === 'undefined') {
  globalThis.ResizeObserver = ResizeObserverStub as unknown as typeof ResizeObserver;
}

if (typeof Element.prototype.scrollIntoView !== 'function') {
  Element.prototype.scrollIntoView = function scrollIntoView(): void {
    // no-op
  };
}
