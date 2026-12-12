"use client";

import { useState, useEffect } from "react";
import { ChevronDown, ChevronUp, Plus, Trash2, Loader2 } from "lucide-react";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Switch } from "@/components/ui/switch";
import { getProviderModels } from "@/lib/api/quick-setup";
import { getSystemConfig } from "@/lib/api/system-config";

interface PresetModel {
  value: string;
  label: string;
  provider: string;
}

interface ModelFallbackConfigCardProps {
  enabled: boolean;
  models: string[];
  onEnabledChange: (enabled: boolean) => void;
  onModelsChange: (models: string[]) => void;
}

export function ModelFallbackConfigCard({
  enabled,
  models,
  onEnabledChange,
  onModelsChange,
}: ModelFallbackConfigCardProps) {
  const [isAdding, setIsAdding] = useState(false);
  const [customModel, setCustomModel] = useState("");
  const [presetModels, setPresetModels] = useState<PresetModel[]>([]);
  const [isLoadingModels, setIsLoadingModels] = useState(false);

  const [current, setCurrent] = useState<{ provider: string; model: string } | null>(null);

  // 只展示主模型所在提供商的其他模型，主备共用同一服务地址和凭据。
  useEffect(() => {
    if (!enabled) return;
    let cancelled = false;

    async function loadModels() {
      setIsLoadingModels(true);
      try {
        const { llm_provider: provider, llm_chat_model: primary } = await getSystemConfig();
        if (cancelled) return;
        setCurrent({ provider, model: primary });
        const choices = await getProviderModels(provider);
        if (cancelled) return;
        setPresetModels(choices
          .filter((model) => model.id.toLowerCase() !== primary.toLowerCase() && model.tool_call)
          .map((model) => ({
            value: provider + ":" + model.id,
            label: model.name,
            provider,
          })));
      } catch {
        // 兼容没有模型目录的自建端点，仍可手动填写。
        if (!cancelled) setPresetModels([]);
      } finally {
        if (!cancelled) setIsLoadingModels(false);
      }
    }

    loadModels();
    return () => { cancelled = true; };
  }, [enabled]);

  // 历史配置可能包含其他提供商，保留条目供管理员调整，明确显示实际优先项。
  const matchesProvider = (value: string) => {
    if (!current) return false;
    const prefix = current.provider.toLowerCase() + ":";
    return value.toLowerCase().startsWith(prefix)
      && value.slice(prefix.length).toLowerCase() !== current.model.toLowerCase()
      && /^[\w.~+-][\w./:~+-]{0,199}$/.test(value.slice(prefix.length)) && !value.includes("://");
  };
  const selected = models.find(matchesProvider);
  const customValue = customModel.trim();
  const canAdd = matchesProvider(customValue) && !models.includes(customValue);

  const handleAddModel = (model: string) => {
    if (!matchesProvider(model) || models.includes(model)) return;
    onModelsChange([...models, model]);
    setIsAdding(false);
    setCustomModel("");
  };

  const handleRemoveModel = (model: string) => {
    onModelsChange(models.filter((m) => m !== model));
  };

  const handleReorder = (fromIndex: number, toIndex: number) => {
    const newModels = [...models];
    const [removed] = newModels.splice(fromIndex, 1);
    newModels.splice(toIndex, 0, removed);
    onModelsChange(newModels);
  };

  const availablePresets = presetModels.filter((m) => matchesProvider(m.value) && !models.includes(m.value));

  return (
    <Card>
      <CardHeader className="pb-4">
        <div className="flex items-center justify-between">
          <div className="space-y-1">
            <CardTitle className="text-base flex items-center gap-2">
              <Label htmlFor="model-fallback-enabled" className="text-base font-semibold">🔀 模型降级</Label>
            </CardTitle>
            <CardDescription>
              仅在输出前遇到超时、限流或服务临时不可用时切换一次
            </CardDescription>
          </div>
          <Switch id="model-fallback-enabled" checked={enabled} onCheckedChange={onEnabledChange} />
        </div>
      </CardHeader>

      {enabled && (
        <CardContent className="space-y-4">
          {/* 备选模型列表 */}
          <div className="space-y-2">
            <div className="text-sm font-medium">
              {current ? "主模型 " + current.provider + ":" + current.model : "备选模型"}
            </div>

            {models.length > 0 ? (
              <div className="divide-y">
                {models.map((model, index) => (
                  <div
                    key={model}
                    className="flex items-center gap-2 py-2"
                  >
                    <Badge variant="secondary" className="w-6 h-6 p-0 flex items-center justify-center text-xs">
                      {index + 1}
                    </Badge>
                    <span className="flex-1 font-mono text-sm truncate">{model}</span>
                    {current && (
                      <Badge variant={model === selected ? "default" : "secondary"}>
                        {model === selected ? "优先使用" : matchesProvider(model) ? "候选" : "不适用"}
                      </Badge>
                    )}
                    <div className="flex gap-1">
                      <Button
                        variant="ghost"
                        size="icon"
                        className="h-7 w-7"
                        disabled={index === 0}
                        onClick={() => handleReorder(index, index - 1)}
                      >
                        <ChevronUp className="h-4 w-4" />
                      </Button>
                      <Button
                        variant="ghost"
                        size="icon"
                        className="h-7 w-7"
                        disabled={index === models.length - 1}
                        onClick={() => handleReorder(index, index + 1)}
                      >
                        <ChevronDown className="h-4 w-4" />
                      </Button>
                      <Button
                        variant="ghost"
                        size="icon"
                        className="h-7 w-7"
                        aria-label="移除"
                        onClick={() => handleRemoveModel(model)}
                      >
                        <Trash2 className="h-4 w-4 text-destructive" />
                      </Button>
                    </div>
                  </div>
                ))}
              </div>
            ) : (
              <div className="text-center py-4 text-muted-foreground text-sm border rounded-lg border-dashed">
                暂无备选模型，请添加
              </div>
            )}
          </div>

          {/* 添加模型 */}
          {!isAdding ? (
            <div className="flex flex-wrap gap-2">
              <DropdownMenu>
                <DropdownMenuTrigger asChild>
                  <Button variant="outline" size="sm" disabled={isLoadingModels || !current}>
                    {isLoadingModels ? (
                      <Loader2 className="h-3 w-3 mr-1 animate-spin" />
                    ) : (
                      <Plus className="h-3 w-3 mr-1" />
                    )}
                    添加预设模型
                    <ChevronDown className="h-3 w-3 ml-1" />
                  </Button>
                </DropdownMenuTrigger>
                <DropdownMenuContent align="start" className="max-h-[300px] overflow-y-auto">
                  {availablePresets.length > 0 ? (
                    availablePresets.map((preset: PresetModel) => (
                      <DropdownMenuItem
                        key={preset.value}
                        onClick={() => handleAddModel(preset.value)}
                      >
                        <span className="text-xs text-muted-foreground w-20">
                          {preset.provider}
                        </span>
                        <span>{preset.label}</span>
                      </DropdownMenuItem>
                    ))
                  ) : (
                    <div className="px-2 py-1 text-sm text-muted-foreground">
                      {isLoadingModels ? "加载中..." : "没有更多可用模型"}
                    </div>
                  )}
                </DropdownMenuContent>
              </DropdownMenu>
              <Button variant="outline" size="sm" disabled={!current} onClick={() => setIsAdding(true)}>
                <Plus className="h-3 w-3 mr-1" />
                自定义模型
              </Button>
            </div>
          ) : (
            <div className="flex gap-2">
              <Input
                placeholder={(current?.provider || "provider") + ":model_name"}
                value={customModel}
                onChange={(e) => setCustomModel(e.target.value)}
                onKeyDown={(e) => {
                  if (e.key === "Enter" && canAdd) {
                    handleAddModel(customValue);
                  }
                }}
                className="font-mono text-sm"
              />
              <Button size="sm" disabled={!canAdd} onClick={() => handleAddModel(customValue)}>
                添加
              </Button>
              <Button
                variant="ghost"
                size="sm"
                onClick={() => {
                  setIsAdding(false);
                  setCustomModel("");
                }}
              >
                取消
              </Button>
            </div>
          )}

          <p className="text-xs text-muted-foreground">
            {!current && !isLoadingModels
              ? "无法读取当前提供商，请检查系统配置后重试。"
              : "只使用同一提供商的首个可用候选。调用工具后不再切换，生效时不叠加模型重试。"}
          </p>
        </CardContent>
      )}
    </Card>
  );
}
