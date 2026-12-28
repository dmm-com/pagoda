import AppsIcon from "@mui/icons-material/Apps";
import { Box, Container, IconButton } from "@mui/material";
import { FC, Suspense, useState } from "react";

import { CommonImportModal } from "components/common/CommonImportModal";
import { Loading } from "components/common/Loading";
import { PageHeader } from "components/common/PageHeader";
import { EntityBreadcrumbs } from "components/entity/EntityBreadcrumbs";
import { EntityControlMenu } from "components/entity/EntityControlMenu";
import { ModelRuleBreachNotice } from "components/entity/ModelRuleBreachNotice";
import { EntryList } from "components/entry/EntryList";
import { useIdParams } from "hooks/useIdParams";
import { usePageTitle } from "hooks/usePageTitle";
import { usePagodaSWR } from "hooks/usePagodaSWR";
import { useTranslation } from "hooks/useTranslation";
import { aironeApiClient } from "repository/AironeApiClient";
import { TITLE_TEMPLATES } from "services";
import { canEdit } from "services/ACLUtil";
import { EntityStatus } from "services/Constants";

interface Props {
  canCreateEntry?: boolean;
}

const EntryListContent: FC<Props> = ({ canCreateEntry = true }) => {
  const { t } = useTranslation();
  const { entityId } = useIdParams({ required: ["entityId"] });

  const [entityAnchorEl, setEntityAnchorEl] =
    useState<HTMLButtonElement | null>(null);
  const [openImportModal, setOpenImportModal] = useState(false);

  const { data: entity } = usePagodaSWR(
    ["entity", entityId],
    () => aironeApiClient.getEntity(entityId),
    { suspense: true, refreshInterval: 15_000 },
  );

  usePageTitle(TITLE_TEMPLATES.entryList, {
    prefix: entity.name,
  });

  return (
    <>
      <EntityBreadcrumbs entity={entity} />

      <PageHeader
        title={entity.name}
        description={t("entry.listPage.description")}
        targetId={entity.id}
        targetKind="model"
        hasOngoingProcess={entity.hasOngoingChanges}
        notice={
          ((entity.status ?? 0) & EntityStatus.BREACH_OF_MODELRULE) !== 0 ? (
            <ModelRuleBreachNotice />
          ) : undefined
        }
      >
        <Box width="50px">
          <IconButton
            id="entity_menu"
            onClick={(e) => {
              setEntityAnchorEl(e.currentTarget);
            }}
          >
            <AppsIcon />
          </IconButton>
          <EntityControlMenu
            entityId={entityId}
            anchorElem={entityAnchorEl}
            handleClose={() => setEntityAnchorEl(null)}
            setOpenImportModal={setOpenImportModal}
            permission={entity.permission}
          />
        </Box>
      </PageHeader>

      <Container>
        <EntryList
          entityId={entityId}
          canCreateEntry={
            canCreateEntry &&
            (entity.permission === undefined || canEdit(entity.permission))
          }
        />
      </Container>
      <CommonImportModal
        openImportModal={openImportModal}
        closeImportModal={() => setOpenImportModal(false)}
      />
    </>
  );
};

export const EntryListPage: FC<Props> = ({ canCreateEntry = true }) => {
  return (
    <Box>
      <Suspense fallback={<Loading />}>
        <EntryListContent canCreateEntry={canCreateEntry} />
      </Suspense>
    </Box>
  );
};
