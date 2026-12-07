import { zodResolver } from "@hookform/resolvers/zod";
import { Box, Typography } from "@mui/material";
import { FC, useCallback, useEffect, useMemo } from "react";
import { useForm } from "react-hook-form";
import { useNavigate } from "react-router";

import { AironeLink } from "components";
import { AironeBreadcrumbs } from "components/common/AironeBreadcrumbs";
import { Loading } from "components/common/Loading";
import { PageHeader } from "components/common/PageHeader";
import { SubmitButton } from "components/common/SubmitButton";
import { ModelRuleForm } from "components/modelRule/ModelRuleForm";
import {
  Schema,
  schema,
} from "components/modelRule/modelRuleForm/ModelRuleFormSchema";
import {
  toModelRuleFormValues,
  toModelRulePayload,
} from "components/modelRule/modelRuleForm/modelRuleFormConversion";
import { useFormNotification } from "hooks/useFormNotification";
import { useIdParams } from "hooks/useIdParams";
import { usePagodaSWR } from "hooks/usePagodaSWR";
import { usePrompt } from "hooks/usePrompt";
import { useTranslation } from "hooks/useTranslation";
import { aironeApiClient } from "repository/AironeApiClient";
import { listModelRulePath, topPath } from "routes/Routes";
import {
  extractAPIException,
  isResponseError,
} from "services/AironeAPIErrorUtil";

const EMPTY_FORM: Schema = { name: "", note: "", attributes: [] };

export const ModelRuleEditPage: FC = () => {
  const { t } = useTranslation();
  const { ruleId } = useIdParams({ optional: ["ruleId"] });
  const willCreate = ruleId == null;

  const navigate = useNavigate();
  const { enqueueSubmitResult } = useFormNotification(
    t("modelRule.target"),
    willCreate,
  );

  const { data: rule, isLoading: ruleLoading } = usePagodaSWR(
    ruleId != null ? ["modelRule", ruleId] : null,
    ruleId != null ? () => aironeApiClient.getModelRule(ruleId) : null,
  );

  // Referred models are chosen from the existing entities
  const { data: referralEntities, isLoading: referralEntitiesLoading } =
    usePagodaSWR(["entities"], async () => {
      const entities = await aironeApiClient.getEntities();
      return entities.results;
    });

  const formValues = useMemo(
    () =>
      rule != null && referralEntities != null
        ? toModelRuleFormValues(rule, referralEntities)
        : undefined,
    [rule, referralEntities],
  );

  const {
    formState: { isValid, isDirty, isSubmitting, isSubmitSuccessful },
    handleSubmit,
    setError,
    setValue,
    control,
  } = useForm<Schema>({
    resolver: zodResolver(schema),
    mode: "onBlur",
    defaultValues: EMPTY_FORM,
    // Sync values when the fetched rule arrives. Dirty fields are kept so a
    // background revalidation does not clobber user edits.
    values: formValues,
    resetOptions: { keepDirtyValues: true },
  });

  usePrompt(isDirty && !isSubmitSuccessful, t("modelRule.form.confirmLeave"));

  useEffect(() => {
    isSubmitSuccessful && navigate(listModelRulePath());
  }, [isSubmitSuccessful, navigate]);

  const handleSubmitOnValid = useCallback(
    async (form: Schema) => {
      const payload = toModelRulePayload(form);
      try {
        if (willCreate) {
          await aironeApiClient.createModelRule(payload);
        } else {
          await aironeApiClient.updateModelRule(ruleId, payload);
        }
        enqueueSubmitResult(true);
      } catch (e) {
        if (e instanceof Error && isResponseError(e)) {
          await extractAPIException<Schema>(
            e,
            (message) =>
              enqueueSubmitResult(
                false,
                t("modelRule.edit.errorDetail", { message }),
              ),
            (name, message) => {
              setError(name, { type: "custom", message: message });
              enqueueSubmitResult(false);
            },
          );
        } else {
          enqueueSubmitResult(false);
        }
      }
    },
    [enqueueSubmitResult, ruleId, setError, t, willCreate],
  );

  const handleCancel = () => {
    navigate(-1);
  };

  if (ruleLoading || referralEntitiesLoading) {
    return <Loading />;
  }

  return (
    <Box className="container-fluid">
      <AironeBreadcrumbs>
        <Typography component={AironeLink} to={topPath()}>
          Top
        </Typography>
        <Typography component={AironeLink} to={listModelRulePath()}>
          {t("modelRule.list.title")}
        </Typography>
        <Typography color="textPrimary">
          {t("modelRule.edit.breadcrumb")}
        </Typography>
      </AironeBreadcrumbs>

      <PageHeader
        title={rule != null ? rule.name : t("modelRule.edit.createTitle")}
        description={rule != null ? t("modelRule.edit.breadcrumb") : undefined}
      >
        <SubmitButton
          name={t("common.save")}
          disabled={!isDirty || !isValid || isSubmitting || isSubmitSuccessful}
          isSubmitting={isSubmitting}
          handleSubmit={handleSubmit(handleSubmitOnValid)}
          handleCancel={handleCancel}
        />
      </PageHeader>

      <Box maxWidth="lg" mx="auto" mb="60px">
        <ModelRuleForm
          control={control}
          setValue={setValue}
          referralEntities={referralEntities ?? []}
        />
      </Box>
    </Box>
  );
};
