import { z } from "zod";

import { translate } from "../../../i18n/config";
import { AttributeTypes } from "../../../services/Constants";

const isObjectLikeType = (type: number): boolean => {
  return (type & AttributeTypes.object.type) !== 0;
};

const isSelectLikeType = (type: number): boolean => {
  return (type & AttributeTypes.select.type) !== 0;
};

export const schema = z.object({
  name: z
    .string()
    .min(1, translate("entity.form.validation.nameRequired"))
    .default(""),
  note: z.string().default(""),
  itemNamePattern: z
    .string()
    .default("")
    .refine(
      (value) => {
        try {
          new RegExp(value);
          return true;
        } catch {
          return false;
        }
      },
      { message: translate("entity.form.validation.invalidRegex") },
    ),
  itemNameType: z.enum(["US", "ID", "AT"]).default("US"),
  isToplevel: z.boolean().default(false),
  bulkOperationsReadonly: z.boolean().optional(),
  deleteChainExcludeEntities: z
    .array(z.object({ id: z.number(), name: z.string() }))
    .default([]),
  // Model rules applied when the model is created (not editable on update)
  rules: z.array(z.object({ id: z.number(), name: z.string() })).optional(),
  isolationRules: z
    .array(
      z.object({
        id: z.number().optional(),
        conditions: z
          .array(
            z.object({
              id: z.number().optional(),
              attr: z.object({
                id: z.number(),
                name: z.string(),
                type: z.number(),
              }),
              strCond: z.string().nullable().default(null),
              refCond: z
                .object({ id: z.number(), name: z.string() })
                .nullable()
                .default(null),
              boolCond: z.boolean().default(false),
              isUnmatch: z.boolean().default(false),
            }),
          )
          .min(1, translate("entity.form.validation.conditionsRequired")),
        action: z.object({
          id: z.number().optional(),
          isPreventAll: z.boolean().default(false),
          preventFrom: z
            .object({ id: z.number(), name: z.string() })
            .nullable()
            .default(null),
        }),
      }),
    )
    .default([]),
  webhooks: z
    .array(
      z.object({
        id: z.number().optional(),
        url: z
          .string()
          .min(1, translate("entity.form.validation.urlRequired"))
          .url(translate("entity.form.validation.invalidUrl"))
          .default(""),
        label: z.string().default(""),
        isEnabled: z.boolean().default(false),
        isVerified: z.boolean().default(false).optional(),
        verificationErrorDetails: z.string().nullable().optional(),
        headers: z
          .array(
            z.object({
              headerKey: z
                .string()
                .min(1, translate("entity.form.validation.headerKeyRequired"))
                .default(""),
              headerValue: z.string().default(""),
            }),
          )
          .default([]),
      }),
    )
    .default([]),
  attrs: z
    .array(
      z
        .object({
          id: z.number().optional(),
          name: z
            .string()
            .min(1, translate("entity.form.validation.attrNameRequired"))
            .default(""),
          type: z.number(),
          isMandatory: z.boolean().default(false),
          isDeleteInChain: z.boolean().default(false),
          isSummarized: z.boolean().default(false),
          isWritable: z.boolean().default(true),
          referral: z
            .array(
              z.object({
                id: z.number(),
                name: z.string(),
              }),
            )
            .default([]),
          note: z.string().default(""),
          defaultValue: z
            .union([
              z.string(),
              z.number(),
              z.boolean(),
              z.array(z.number().int().positive()),
              z.null(),
            ])
            .optional(),
          choices: z
            .array(
              z.object({
                // value is the backend-assigned internal id. New rows omit it;
                // existing rows keep it so the server can rename labels in place.
                value: z.string().optional(),
                label: z
                  .string()
                  .min(
                    1,
                    translate("entity.form.validation.choiceLabelRequired"),
                  ),
              }),
            )
            .nullable()
            .optional(),
          choicesInUse: z.array(z.string()).optional(),
          nameOrder: z.string().default("0"),
          namePrefix: z.string().default(""),
          namePostfix: z.string().default(""),
          displayAttr: z.string().default(""),
        })
        .refine(
          (attr) => {
            // Object-like types require a referral
            if (isObjectLikeType(attr.type)) {
              return attr.referral.length > 0;
            }
            return true;
          },
          {
            message: translate("entity.form.validation.referralRequired"),
            path: ["referral"],
          },
        )
        .refine(
          (attr) => {
            // SELECT / MULTI_SELECT require non-empty choices
            if (isSelectLikeType(attr.type)) {
              return Array.isArray(attr.choices) && attr.choices.length > 0;
            }
            return true;
          },
          {
            message: translate("entity.form.validation.choicesRequired"),
            path: ["choices"],
          },
        )
        .refine(
          (attr) => {
            // SELECT / MULTI_SELECT labels must be unique
            if (isSelectLikeType(attr.type) && Array.isArray(attr.choices)) {
              const labels = attr.choices.map((c) => c.label);
              return new Set(labels).size === labels.length;
            }
            return true;
          },
          {
            message: translate("entity.form.validation.choiceLabelUnique"),
            path: ["choices"],
          },
        ),
    )
    .default([])
    .superRefine((attrs, ctx) => {
      const nameCounts = new Map<string, number[]>();
      attrs.forEach((attr, index) => {
        if (attr.name) {
          const indices = nameCounts.get(attr.name) || [];
          indices.push(index);
          nameCounts.set(attr.name, indices);
        }
      });
      nameCounts.forEach((indices) => {
        if (indices.length > 1) {
          indices.forEach((index) => {
            ctx.addIssue({
              code: z.ZodIssueCode.custom,
              message: translate("entity.form.validation.duplicateAttrName"),
              path: [index, "name"],
            });
          });
        }
      });
    }),
});

export type Schema = z.infer<typeof schema>;
