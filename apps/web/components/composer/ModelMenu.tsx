"use client";

import { Badge } from "@/components/ui/Badge";
import { Glyph } from "@/components/ui/glyph";
import { MenuItem, MenuLabel, MenuNote, Popover } from "@/components/ui/Popover";
import { useChatModel } from "@/lib/chat-model";
import { useI18n } from "@/lib/i18n/I18nProvider";

/**
 * The composer's model button: Auto by default. A Forge plan with model choice
 * (Pro, Scale) or a BYOK key lists models; other plans see Auto with a note and a
 * link to the plans. The choice is stored under one key (`lib/chat-model`), so the
 * first run of a new project, and every kind of project, uses it.
 */
export function ModelMenu({
  disabled,
  upgradeHref = "/dashboard/pricing",
  align = "end",
  width = "min(300px, calc(100vw - 24px))",
}: {
  disabled?: boolean;
  upgradeHref?: string;
  /** Which edge of the button the list lines up with: `start` opens towards the right, `end` towards the left. */
  align?: "start" | "end";
  /** Width of the list; it never goes wider than the screen. */
  width?: number | string;
}) {
  const { t } = useI18n();
  const { models, value, locked, ownKey, choose } = useChatModel();

  const current = value === "auto" || locked ? null : models.find((m) => m.slug === value) ?? null;
  const currentLabel = current ? current.label : t("uiModelAuto");

  return (
    <Popover
      tone="dark"
      role="listbox"
      side="top"
      align={align}
      label={t("uiModel")}
      width={width}
      className="f-model-pop"
      fit={440}
      trigger={
        <button type="button" className="f-c-btn f-model-btn" disabled={disabled} aria-label={`${t("uiModel")}: ${currentLabel}`}>
          <span className="f-model-dot" aria-hidden />
          <span className="f-model-name">{currentLabel}</span>
          <Glyph name="chevron-down" className="f-caret" />
        </button>
      }
    >
      {(close) => (
        <>
          <MenuLabel>{t("uiModel")}</MenuLabel>
          <MenuItem
            role="option"
            icon="sparkles"
            selected={!current}
            hint={t("uiModelAutoHint")}
            meta={ownKey ? undefined : <Badge tone="free">Free</Badge>}
            onClick={() => {
              choose("auto");
              close();
            }}
          >
            {t("uiModelAuto")}
          </MenuItem>
          {models.map((m) => (
            <MenuItem
              key={m.slug}
              role="option"
              icon="cpu"
              selected={current?.slug === m.slug}
              hint={m.provider || m.slug.split("/")[0]}
              meta={ownKey ? undefined : <Badge tone="pro">Pro</Badge>}
              onClick={() => {
                choose(m.slug);
                close();
              }}
            >
              {m.label}
            </MenuItem>
          ))}
          {locked ? (
            <MenuNote>
              {t("uiModelPlanNote")}{" "}
              <a href={upgradeHref} style={{ color: "#FFB48A", fontWeight: 600 }}>
                {t("uiModelUpgrade")}
              </a>
            </MenuNote>
          ) : null}
        </>
      )}
    </Popover>
  );
}
