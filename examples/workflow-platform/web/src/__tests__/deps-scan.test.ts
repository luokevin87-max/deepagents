import { existsSync, readFileSync, readdirSync } from 'node:fs';
import { join } from 'node:path';
import { describe, expect, it } from 'vitest';

// vitest 以项目根（web/）为 cwd 运行测试。
const projectRoot = process.cwd();
const srcDir = join(projectRoot, 'src');
const pkgPath = join(projectRoot, 'package.json');
const nodeModulesDir = join(projectRoot, 'node_modules');

/** 任务红线：禁止直接依赖的包。 */
const FORBIDDEN_PACKAGES = [
  '@douyinfe/semi-ui',
  '@douyinfe/semi-icons',
  '@flowgram.ai/form-materials',
  '@flowgram.ai/fixed-layout-editor',
];
const FORBIDDEN_RUNTIME_PREFIX = '@flowgram.ai/runtime';

function collectSourceFiles(dir: string): string[] {
  const files: string[] = [];
  for (const entry of readdirSync(dir, { withFileTypes: true })) {
    const fullPath = join(dir, entry.name);
    if (entry.isDirectory()) {
      files.push(...collectSourceFiles(fullPath));
    } else if (/\.tsx?$/.test(entry.name) && !/\.test\.tsx?$/.test(entry.name)) {
      files.push(fullPath);
    }
  }
  return files;
}

function readPackageJson(): Record<string, unknown> {
  return JSON.parse(readFileSync(pkgPath, 'utf8')) as Record<string, unknown>;
}

describe('Day-0 报告1：依赖扫描（无 Semi UI / Runtime / fixed / form-materials）', () => {
  it('FlowGram 精确 pin 1.0.16（无 ^ 前缀）', () => {
    const pkg = readPackageJson();
    const dependencies = pkg.dependencies as Record<string, string>;
    expect(dependencies['@flowgram.ai/free-layout-editor']).toBe('1.0.16');
  });

  it('package.json 不声明任何禁用依赖', () => {
    const pkg = readPackageJson();
    const all = {
      ...(pkg.dependencies as Record<string, string>),
      ...(pkg.devDependencies as Record<string, string>),
    };
    for (const name of FORBIDDEN_PACKAGES) {
      expect(all[name]).toBeUndefined();
    }
    for (const name of Object.keys(all)) {
      expect(name.startsWith(FORBIDDEN_RUNTIME_PREFIX)).toBe(false);
    }
  });

  it('node_modules 中不存在 @douyinfe 与禁用包目录', () => {
    expect(existsSync(join(nodeModulesDir, '@douyinfe'))).toBe(false);
    for (const name of FORBIDDEN_PACKAGES) {
      expect(existsSync(join(nodeModulesDir, name))).toBe(false);
    }
    const flowgramDirs = readdirSync(join(nodeModulesDir, '@flowgram.ai'));
    for (const dir of flowgramDirs) {
      expect(dir.startsWith('runtime')).toBe(false);
    }
  });

  it('src 渲染路径源码不 import 禁用包', () => {
    const sourceFiles = collectSourceFiles(srcDir);
    expect(sourceFiles.length).toBeGreaterThan(0);
    for (const file of sourceFiles) {
      const content = readFileSync(file, 'utf8');
      for (const name of FORBIDDEN_PACKAGES) {
        expect(content.includes(name), `${file} 含 ${name}`).toBe(false);
      }
      expect(content.includes(FORBIDDEN_RUNTIME_PREFIX), `${file} 含 runtime`).toBe(false);
    }
  });
});
