const operation = __CLI__.args.operation;
if (operation === "open") {
    const pages = await eda.dmt_Schematic.getAllSchematicPagesInfo();
    if (!Array.isArray(pages) || pages.length !== 1) {
        throw new Error(`首版需要且仅支持一张原理图，实际读取到 ${pages?.length ?? 0} 张`);
    }
    const tab = await eda.dmt_EditorControl.openDocument(pages[0].uuid);
    if (!tab) throw new Error("无法打开原理图");
    await eda.dmt_EditorControl.waitForDocumentReady(tab);
    await eda.sch_Document.waitForAllDocsConsistent();
    return { version: await eda.sys_Environment.getEditorCurrentVersion() };
}
if (operation === "bom") {
    const file = await eda.sch_ManufactureData.getBomFile("BOM", "csv");
    return { text: file ? await file.text() : null };
}
if (operation === "net") {
    const file = await eda.sch_ManufactureData.getNetlistFile("Netlist", ESYS_NetlistType.JLCEDA_PRO);
    return { text: file ? await file.text() : null };
}
if (operation === "refs") {
    const parts = await eda.sch_PrimitiveComponent.getAll(ESCH_PrimitiveComponentType.COMPONENT);
    const refs = parts.map(part => part.getState_Designator());
    return { items: refs.every(ref => typeof ref === "string" && ref.trim() && !ref.includes("?")) ? refs : null };
}
throw new Error("未知导出操作");
