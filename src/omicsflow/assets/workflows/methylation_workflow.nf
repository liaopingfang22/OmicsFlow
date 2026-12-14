nextflow.enable.dsl = 2

params.sample_sheet = null
params.genome_dir = null
params.output_dir = "./results"
params.threads = 8
params.singularity_cache = "/data/singularity"

include { BISMARK_ALIGN; BISMARK_DEDUPLICATE; BISMARK_METHYLATION; METHYLKIT_DMR } from "../modules/methylation/methylation_analysis.nf"

workflow {
    log.info "pipeline=${workflow.scriptName} out=${params.output_dir}"

    Channel.fromPath(params.sample_sheet).splitCsv(header: true, sep: '\t')
        .map { row -> tuple(row.sample_id, file(row.read1), file(row.read2)) }
        .set { samples_ch }

    BISMARK_ALIGN(samples_ch, file(params.genome_dir))
    BISMARK_DEDUPLICATE(BISMARK_ALIGN.out.bam)
    BISMARK_METHYLATION(BISMARK_DEDUPLICATE.out.bam)
    METHYLKIT_DMR(BISMARK_METHYLATION.out.cpg.map { s, c -> c }.collect(), file("NO_FILE"))
}

