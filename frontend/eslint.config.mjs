import { defineConfig, globalIgnores } from "eslint/config";
import nextVitals from "eslint-config-next/core-web-vitals";
import nextTs from "eslint-config-next/typescript";

const eslintConfig = defineConfig([
  ...nextVitals,
  ...nextTs,
  // Override default ignores of eslint-config-next.
  globalIgnores([
    // Default ignores of eslint-config-next:
    ".next/**",
    "out/**",
    "build/**",
    "next-env.d.ts",
    // 主站、嵌入组件和两个 SDK 均检查源文件，避免把生成的 bundle 当成业务源码。
    "dist/**",
    "packages/*/dist/**",
  ]),
]);

export default eslintConfig;
