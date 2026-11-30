import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { test as base } from "@playwright/test";
import {
  PlaywrightAiFixture,
  type PlayWrightAiFixtureType,
  overrideAIConfig,
} from "@midscene/web/playwright";

function readDotEnv(filePath: string): Record<string, string> {
  const out: Record<string, string> = {};
  if (!fs.existsSync(filePath)) return out;
  const content = fs.readFileSync(filePath, "utf-8");
  for (const rawLine of content.split(/\r?\n/)) {
    const line = rawLine.trim();
    if (!line || line.startsWith("#")) continue;
    const eq = line.indexOf("=");
    if (eq <= 0) continue;
    const key = line.slice(0, eq).trim();
    let val = line.slice(eq + 1).trim();
    if (
      (val.startsWith('"') && val.endsWith('"')) ||
      (val.startsWith("'") && val.endsWith("'"))
    ) {
      val = val.slice(1, -1);
    }
    if (key) out[key] = val;
  }
  return out;
}

export function bootstrapMidsceneConfig(): { configured: boolean; modelName: string } {
  const cairnHome = process.env.CAIRN_HOME?.trim() || path.join(os.homedir(), ".cairn");
  const cairnEnv = readDotEnv(path.join(cairnHome, ".env"));

  const apiKey =
    process.env.MIDSCENE_MODEL_API_KEY?.trim() ||
    process.env.GEMINI_API_KEY?.trim() ||
    cairnEnv.GEMINI_API_KEY?.trim() ||
    "";

  const modelName =
    process.env.MIDSCENE_MODEL_NAME?.trim() ||
    process.env.GEMINI_MODEL?.trim() ||
    cairnEnv.GEMINI_MODEL?.trim() ||
    "gemini-4-neon";

  const baseUrl =
    process.env.MIDSCENE_MODEL_BASE_URL?.trim() ||
    "https://generativelanguage.googleapis.com/v1beta/openai/";

  const modelFamily = process.env.MIDSCENE_MODEL_FAMILY?.trim() || "gemini";

  if (!apiKey) {
    return { configured: false, modelName };
  }

  // Propagate into process.env and Midscene runtime config (never logs the key)
  process.env.MIDSCENE_MODEL_API_KEY = apiKey;
  process.env.MIDSCENE_MODEL_BASE_URL = baseUrl;
  process.env.MIDSCENE_MODEL_NAME = modelName;
  process.env.MIDSCENE_MODEL_FAMILY = modelFamily;

  overrideAIConfig({
    MIDSCENE_MODEL_API_KEY: apiKey,
    MIDSCENE_MODEL_BASE_URL: baseUrl,
    MIDSCENE_MODEL_NAME: modelName,
    MIDSCENE_MODEL_FAMILY: modelFamily,
  });

  return { configured: true, modelName };
}

export const MIDSCENE_STATUS = bootstrapMidsceneConfig();

export const aiTest = base.extend<PlayWrightAiFixtureType>(
  PlaywrightAiFixture({
    waitForNetworkIdleTimeout: 5_000,
  }),
);
