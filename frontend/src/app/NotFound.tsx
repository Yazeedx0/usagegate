import { Link } from "react-router";
import { Page } from "@/design/layout";
import { Button } from "@/design/primitives";
import { EmptyState } from "@/design/states";

export function NotFound() {
  return (
    <Page>
      <EmptyState title="This page doesn't exist" action={<Button asChild size="sm" variant="primary"><Link to="/">Back to overview</Link></Button>}>
        The link may be outdated, or the page belongs to a later release.
      </EmptyState>
    </Page>
  );
}
