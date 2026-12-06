"use client";

import { Cpu } from "lucide-react";
import { useId } from "react";

import { Icon } from "@/components/ui/icon";
import { useChatModel } from "@/lib/chat-model";
import { useI18n } from "@/lib/i18n/I18nProvider";

/** Same storage as the builder composer: the first run of the new project uses it. */
export { CHAT_MODEL_KEY } from "@/lib/chat-model";

/**
 * The builder's model choice, offered from the home. Hidden unless the API lists
 * models for the account: a plan with model choice, or a BYOK key (the list is
 * what that key reaches among the models Forge allows).
 */
export function ModelPicker({ disabled }: { disabled?: boolean }) {
  const { t } = useI18n();
  const model = useChatModel();
  const id = useId();

  if (!model.pickable) return null;

  return (
    <label className="fdh-pill fdh-model" htmlFor={id}>
      <Icon icon={Cpu} className="ui-icon-sm" />
      <span className="sr-only">{t("homeModelAria")}</span>
      <select id={id} value={model.value} disabled={disabled} onChange={(e) => model.choose(e.target.value)}>
        <option value="auto">{t("modelAuto")}</option>
        {model.models.map((item) => (
          <option key={item.slug} value={item.slug}>
            {item.label}
          </option>
        ))}
      </select>
    </label>
  );
}
