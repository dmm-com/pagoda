import { z } from "zod";

import { translate } from "i18n/config";
import { BaseAttributeTypes } from "services/Constants";

const referralSchema = z.object({
  id: z.number(),
  name: z.string(),
});

const attributeSchema = z.object({
  name: z.string().min(1, translate("modelRule.form.attrNameRequired")),
  type: z.number(),
  referral: z.array(referralSchema).default([]),
  // Text as entered in the form; converted to the API value on submit
  defaultValue: z.string().default(""),
  // The default value as received from the API. Kept so that rules whose
  // default value cannot be edited here (array types) are not cleared on save.
  defaultValueRaw: z.unknown().optional(),
});

export const schema = z
  .object({
    name: z.string().min(1, translate("modelRule.form.nameRequired")),
    note: z.string().default(""),
    attributes: z.array(attributeSchema).default([]),
  })
  .superRefine((value, ctx) => {
    value.attributes.forEach((attr, index) => {
      const isObject = (attr.type & BaseAttributeTypes.object) !== 0;
      if (isObject && attr.referral.length === 0) {
        ctx.addIssue({
          code: z.ZodIssueCode.custom,
          path: ["attributes", index, "referral"],
          message: translate("modelRule.form.referralRequired"),
        });
      }
    });
  });

export type Schema = z.infer<typeof schema>;
