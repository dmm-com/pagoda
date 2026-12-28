import { Box, Typography } from "@mui/material";
import { FC } from "react";

import { AironeLink } from "components";
import { AironeBreadcrumbs } from "components/common/AironeBreadcrumbs";
import { PageHeader } from "components/common/PageHeader";
import { ModelRuleList } from "components/modelRule/ModelRuleList";
import { useTranslation } from "hooks/useTranslation";
import { topPath } from "routes/Routes";

export const ModelRuleListPage: FC = () => {
  const { t } = useTranslation();

  return (
    <Box>
      <AironeBreadcrumbs>
        <Typography component={AironeLink} to={topPath()}>
          Top
        </Typography>
        <Typography color="textPrimary">{t("modelRule.list.title")}</Typography>
      </AironeBreadcrumbs>

      <PageHeader title={t("modelRule.list.title")}></PageHeader>
      <ModelRuleList />
    </Box>
  );
};
