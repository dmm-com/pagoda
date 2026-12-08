import { FC, ReactNode, useMemo } from "react";
import { SWRConfig } from "swr";

import { ErrorHandler } from "ErrorHandler";
import { CheckTerms } from "components/common/CheckTerms";
import { Plugin, extractRoutes } from "plugins";
import { AppRouter } from "routes/AppRouter";
import "i18n/config";

interface Props {
  headerAddon?: ReactNode;
  customRoutes?: {
    path: string;
    element: ReactNode;
  }[];
  customIframeRoutes?: {
    path: string;
    element: ReactNode;
  }[];
  plugins?: Plugin[];
}

export const AppBase: FC<Props> = ({
  headerAddon,
  customRoutes,
  customIframeRoutes,
  plugins = [],
}) => {
  const allCustomRoutes = [...(customRoutes || []), ...extractRoutes(plugins)];

  // Convert plugins array to Map for O(1) lookup
  const pluginMap = useMemo(
    () => new Map(plugins.map((p) => [p.id, p])),
    [plugins],
  );

  return (
    <SWRConfig value={{ revalidateOnFocus: true, dedupingInterval: 2000 }}>
      <ErrorHandler>
        <CheckTerms>
          <AppRouter
            headerAddon={headerAddon}
            customRoutes={allCustomRoutes}
            customIframeRoutes={customIframeRoutes}
            pluginMap={pluginMap}
          />
        </CheckTerms>
      </ErrorHandler>
    </SWRConfig>
  );
};
