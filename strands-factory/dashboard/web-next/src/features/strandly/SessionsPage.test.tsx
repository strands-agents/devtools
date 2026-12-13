import { renderToString } from "react-dom/server";
import { MantineProvider } from "@mantine/core";
import { describe, expect, it } from "vitest";
import { SearchResults } from "./SessionsPage";

describe("SearchResults", () => {
  it("is a labelled live region with a heading", () => {
    const html = renderToString(
      <MantineProvider>
        <SearchResults found={{ data: [], loading: false, error: null }} onOpen={() => {}} />
      </MantineProvider>,
    );
    expect(html).toMatch(/role="region" aria-label="Past session search results" aria-live="polite"/);
    expect(html).toMatch(/<h3[^>]*>Search results<\/h3>/);
  });
});
